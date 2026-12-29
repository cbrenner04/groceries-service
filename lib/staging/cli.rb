# frozen_string_literal: true

require "json"
require "open3"

# External commands used by the local staging tasks.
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

  def active_workflow
    runs = api("/actions/runs?event=workflow_dispatch&per_page=100").fetch("workflow_runs")
    run = runs.find { |entry| WORKFLOWS.include?(entry.fetch("path")) && entry.fetch("status") != "completed" }
    "#{run.fetch('status')} #{RUNS_URL}/#{run.fetch('id')}" if run
  end

  def instances
    result = capture("aws", "lightsail", "get-instances", "--region", "us-east-1", "--output", "json", "--no-cli-pager")
    JSON.parse(result).fetch("instances")
  end

  def public_ip
    capture("curl", "-4fsS", "--max-time", "10", "https://checkip.amazonaws.com").strip
  end

  def dispatch(workflow, inputs)
    branch = api("").fetch("default_branch")
    response = api("/actions/workflows/#{workflow}.yml/dispatches", body: { ref: branch, inputs: })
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

  def api(path, body: nil)
    args = ["gh", "api", "--hostname", "github.com", "repos/#{REPOSITORY}#{path}"]
    args.push("--method", "POST", "-H", "X-GitHub-Api-Version: 2026-03-10", "--input", "-") if body
    JSON.parse(capture(*args, input: body ? JSON.generate(body) : ""))
  end

  def capture(command, *, input: "")
    output, _, status = Open3.capture3(command, *, stdin_data: input)
    return output if status.success?

    hint = { "gh" => "Check gh auth status and repository Actions access.",
             "aws" => "Check AWS_PROFILE and Lightsail GetInstances access in us-east-1.",
             "curl" => "Set STAGING_IPV4 to your public IPv4." }
    raise Staging::Error, "#{command} failed. #{hint.fetch(command)}"
  rescue Errno::ENOENT
    raise Staging::Error, "Install #{command} to use this task."
  end
end
