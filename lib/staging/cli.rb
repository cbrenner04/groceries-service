# frozen_string_literal: true

require "json"
require "open3"
require "tmpdir"

# External commands used by the local staging and production tasks.
class Staging::CLI
  REPOSITORY = "cbrenner04/groceries-service"
  RUNS_URL = "https://github.com/#{REPOSITORY}/actions/runs".freeze
  WORKFLOWS = %w[.github/workflows/run-staging.yml .github/workflows/manage-staging.yml].freeze

  def initialize(output)
    @output = output
  end

  def authenticate
    capture("gh", "auth", "status", "--active", "--hostname", "github.com")
  end

  def active_workflow(production: false)
    path = production ? "/actions/workflows/deploy-aws-release.yml/runs" : "/actions/runs"
    runs = api("#{path}?event=workflow_dispatch&per_page=100").fetch("workflow_runs")
    run = runs.find { |entry| entry.fetch("status") != "completed" && conflicts?(entry, production:) }
    "#{run.fetch('status')} #{RUNS_URL}/#{run.fetch('id')}" if run
  end

  def instances
    result = capture("aws", "lightsail", "get-instances", "--region", "us-east-1", "--output", "json", "--no-cli-pager")
    JSON.parse(result).fetch("instances")
  end

  def public_ip
    capture("curl", "-4fsS", "--max-time", "10", "https://checkip.amazonaws.com").strip
  end

  def staging_release(run_id)
    unless Staging::RUN_ID.match?(run_id)
      raise Staging::Error, "Expected STAGING_RUN_ID in run-attempt form, e.g. 123456789-1."
    end

    run, attempt = run_id.split("-")
    verify_attempt(run, attempt)
    connection = read_connection(run, run_id)
    verify_release(connection, run_id)
    connection
  end

  def dispatch(workflow, inputs)
    body = { ref: default_branch, inputs: inputs.transform_values(&:to_s) }
    response = api("/actions/workflows/#{workflow}.yml/dispatches", body:)
    id = response["workflow_run_id"]
    unless id.is_a?(Integer) && id.positive?
      raise Staging::Error, "No dispatch ID returned. Check GitHub Actions before retrying."
    end

    @output.puts "Watching #{RUNS_URL}/#{id}"
    unless system("gh", "run", "watch", id.to_s, "--repo", "github.com/#{REPOSITORY}", "--exit-status", "--compact")
      raise Staging::Error, "Could not confirm success. Check #{RUNS_URL}/#{id} before retrying."
    end

    id
  end

  private

  def conflicts?(entry, production:)
    path = entry.fetch("path")
    return !production && WORKFLOWS.include?(path) unless path == ".github/workflows/deploy-aws-release.yml"

    rehearsal = entry["display_title"].to_s.start_with?("Deploy AWS release (disposable-rehearsal")
    production ? !rehearsal : rehearsal
  end

  def default_branch
    @default_branch ||= api("").fetch("default_branch")
  end

  def verify_attempt(run, attempt)
    metadata = api("/actions/runs/#{run}/attempts/#{attempt}")
    fields = %w[id run_attempt path head_branch event status conclusion]
    expected = [run.to_i, attempt.to_i, ".github/workflows/run-staging.yml", default_branch,
                "workflow_dispatch", "completed", "success"]
    return if metadata.values_at(*fields) == expected

    raise Staging::Error, "Expected a successful Run AWS staging attempt on #{default_branch}."
  end

  def read_connection(run, run_id)
    name = "staging-connection-#{run_id}"
    artifacts = api("/actions/runs/#{run}/artifacts?name=#{name}").fetch("artifacts")
    unless artifacts.size == 1 && artifacts.first.values_at("name", "expired") == [name, false]
      raise Staging::Error, "Expected one unexpired retained staging connection for #{run_id}."
    end

    Dir.mktmpdir do |dir|
      capture("gh", "run", "download", run, "--repo", "github.com/#{REPOSITORY}",
              "--name", name, "--dir", dir)
      path = File.join(dir, "staging-connection.json")
      return JSON.parse(File.binread(path)) if File.file?(path) && !File.symlink?(path) && File.size(path) < 4096

      raise Staging::Error, "Expected a retained staging connection for #{run_id}."
    end
  end

  def verify_release(connection, run_id)
    commit, id, sha = connection.values_at("service_commit", "release_artifact_id", "release_sha256")
    unless connection["run_id"] == run_id && /\A[0-9a-f]{40}\z/.match?(commit) &&
           /\A[1-9]\d*\z/.match?(id) && /\A[0-9a-f]{64}\z/.match?(sha)
      raise Staging::Error, "Invalid release identity for #{run_id}."
    end

    run, attempt = run_id.split("-")
    artifact = api("/actions/artifacts/#{id}")
    expected = [id.to_i, "groceries-service-#{commit}-#{attempt}", false]
    return if artifact.values_at("id", "name", "expired") == expected && artifact.dig("workflow_run", "id") == run.to_i

    raise Staging::Error, "Release artifact expired or does not match #{run_id}."
  end

  def api(path, body: nil)
    args = ["gh", "api", "--hostname", "github.com", "repos/#{REPOSITORY}#{path}"]
    args.push("--method", "POST", "-H", "X-GitHub-Api-Version: 2026-03-10", "--input", "-") if body
    JSON.parse(capture(*args, input: body ? JSON.generate(body) : ""))
  end

  def capture(command, *, input: "")
    output, error, status = Open3.capture3(command, *, stdin_data: input)
    return output if status.success?

    if command == "gh" && !input.empty? && error.include?("HTTP 422")
      raise Staging::Error, "GitHub rejected the workflow dispatch (HTTP 422). Check the workflow inputs and ref."
    end

    hint = { "gh" => "Check gh auth status and repository Actions access.",
             "aws" => "Check AWS_PROFILE and Lightsail GetInstances access in us-east-1.",
             "curl" => "Set STAGING_IPV4 to your public IPv4." }
    raise Staging::Error, "#{command} failed. #{hint.fetch(command)}"
  rescue Errno::ENOENT
    raise Staging::Error, "Install #{command} to use this task."
  end
end
