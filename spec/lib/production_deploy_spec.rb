# frozen_string_literal: true

require "rails_helper"
require "rake"
require_relative "../../lib/production_deploy"

RSpec.describe ProductionDeploy do
  subject(:deploy) { described_class.new(env:, input:, output: console, cli:) }

  let(:env) { { "STAGING_RUN_ID" => "123-2" } }
  let(:input) { StringIO.new("deploy 123-2\n") }
  let(:console) { StringIO.new }
  let(:cli) { Staging::CLI.new(console) }
  let(:dispatches) { [] }
  let(:hosts) { [] }
  let(:runs) { [] }
  let(:lookup_command) do
    path = "repos/cbrenner04/groceries-service/actions/runs/456?exclude_pull_requests=true"
    ["gh", "api", "--hostname", "github.com", path, "--include", "--silent"]
  end
  let(:connections) { [{ name: "staging-connection-123-2", expired: false }] }
  let(:attempt) do
    { id: 123, run_attempt: 2, path: ".github/workflows/run-staging.yml", head_branch: "main",
      event: "workflow_dispatch", status: "completed", conclusion: "success" }
  end
  let(:connection) do
    { run_id: "123-2", service_commit: "a" * 40, release_artifact_id: "789", release_sha256: "b" * 64 }
  end
  let(:artifact) do
    { id: 789, name: "groceries-service-#{'a' * 40}-2", expired: false, workflow_run: { id: 123 } }
  end

  before do
    allow(Kernel).to receive(:system).and_return(true)
    allow(Open3).to receive(:capture3) do |*args, stdin_data:|
      result = case args.first(2)
               when %w[gh auth] then ""
               when %w[aws lightsail] then JSON.generate(instances: hosts)
               when %w[gh api] then JSON.generate(api_response(args, stdin_data))
               when %w[gh run] then download(args)
               end
      [result, "", instance_double(Process::Status, success?: true)]
    end
    allow(Open3).to receive(:capture3).with(*lookup_command).and_return(lookup_response(200))
  end

  def lookup_response(code)
    ["HTTP/2.0 #{code}\r\n", "", instance_double(Process::Status, success?: code == 200)]
  end

  def api_response(args, input)
    path = args.fetch(4).delete_prefix("repos/cbrenner04/groceries-service")
    case path
    when "" then { default_branch: "main" }
    when %r{\A/actions/workflows/deploy-aws-release\.yml/runs\?} then { workflow_runs: runs }
    when "/actions/runs/123/attempts/2" then attempt
    when "/actions/runs/123/artifacts?name=staging-connection-123-2" then { artifacts: connections }
    when "/actions/artifacts/789" then artifact
    when "/actions/workflows/deploy-aws-release.yml/dispatches"
      request = JSON.parse(input)
      expect(request.fetch("inputs").values).to all(be_a(String))
      dispatches << request
      { workflow_run_id: 456 }
    end
  end

  def download(args)
    expect(args).to include("download", "123", "--name", "staging-connection-123-2")
    File.write(File.join(args.last, "staging-connection.json"), JSON.generate(connection)) if connection
    ""
  end

  def invoke
    allow(described_class).to receive(:new).and_return(deploy)
    Rake.with_application do
      load Rails.root.join("lib/tasks/production.rake")
      Rake::Task["production:deploy"].invoke
    end
  end

  it "promotes a retained attempt after teardown and watches only the returned production run" do
    invoke

    expect(Open3).not_to have_received(:capture3).with("aws", any_args)
    expect(console.string).to include("PRODUCTION", "123-2", "a" * 40, "789", "b" * 64, "actions/runs/456")
    inputs = { "target" => "production", "staging_run_id" => "123-2", "confirm_local_e2e_passed" => "true" }
    expect(dispatches).to eq([{ "ref" => "main", "inputs" => inputs }])
    expect(Kernel).to have_received(:system).with("gh", "run", "watch", "456", any_args)
  end

  %w[queued in_progress waiting].each do |status|
    it "links to a #{status} production deployment before prompting" do
      runs << { path: ".github/workflows/deploy-aws-release.yml", id: 888, status: }
      expect { deploy.run }.to raise_error(Staging::Error, %r{#{status} .*actions/runs/888})
      expect(console.string).to be_empty
      expect(dispatches).to be_empty
    end
  end

  it "flushes the prompt and rechecks production after the operator confirms" do
    runs << { path: ".github/workflows/deploy-aws-release.yml", id: 888, status: "completed" }
    allow(console).to receive(:flush).and_call_original
    allow(input).to receive(:gets) do
      expect(console).to have_received(:flush)
      runs << { path: ".github/workflows/deploy-aws-release.yml", id: 999, status: "waiting" }
      "deploy 123-2\n"
    end
    expect { deploy.run }.to raise_error(Staging::Error, %r{actions/runs/999})
    expect(dispatches).to be_empty
  end

  it "checks for a single unexpired connection before attempting any download" do
    connections.first[:expired] = true
    expect { deploy.run }.to raise_error(Staging::Error, /unexpired retained staging connection for 123-2/)
    connections << { name: "staging-connection-123-2", expired: false }
    expect { deploy.run }.to raise_error(Staging::Error, /retained staging connection/)
    connections.clear
    expect { deploy.run }.to raise_error(Staging::Error, /retained staging connection/)
    expect(Open3).not_to have_received(:capture3).with("gh", "run", "download", any_args)
    expect(dispatches).to be_empty
  end

  it "discovers the owned staging attempt if no run ID is supplied" do
    env.clear
    hosts << { name: "groceries-staging-123-2", state: { name: "running" },
               tags: [{ key: "groceries-environment", value: "disposable-staging" },
                      { key: "groceries-run-id", value: "123-2" },
                      { key: "groceries-expires-at", value: 1.day.from_now.utc.iso8601 }] }
    deploy.run

    expect(dispatches.first.dig("inputs", "staging_run_id")).to eq("123-2")
  end

  it "never guesses a run when staging is down or the supplied attempt is malformed" do
    env.clear
    expect { deploy.run }.to raise_error(Staging::Error, /No active staging host/)
    env["STAGING_RUN_ID"] = "123"
    expect { deploy.run }.to raise_error(Staging::Error, /run-attempt/)
    expect(dispatches).to be_empty
  end

  it "rejects unsuccessful or untrusted staging attempts" do
    attempt[:conclusion] = "failure"
    expect { deploy.run }.to raise_error(Staging::Error, /successful/)
    attempt.merge!(conclusion: "success", head_branch: "feature")
    expect { deploy.run }.to raise_error(Staging::Error, /successful/)
    expect(dispatches).to be_empty
  end

  it "rejects missing, mismatched or malformed connection details" do
    connection[:run_id] = "123-1"
    expect { deploy.run }.to raise_error(Staging::Error, /Invalid release identity/)
    connection.merge!(run_id: "123-2", release_sha256: "wrong")
    expect { deploy.run }.to raise_error(Staging::Error, /Invalid release identity/)
    allow(cli).to receive(:instances).and_raise(JSON::ParserError)
    env.clear
    expect { deploy.run }.to raise_error(Staging::Error, /metadata/)
    expect(dispatches).to be_empty
  end

  context "without a retained connection" do
    let(:connection) { nil }

    it "stops before confirmation" do
      expect { deploy.run }.to raise_error(Staging::Error, /retained staging connection/)
      expect(dispatches).to be_empty
    end
  end

  it "refuses expired artifacts or releases from another workflow run" do
    artifact[:expired] = true
    expect { deploy.run }.to raise_error(Staging::Error, /expired/)
    artifact.merge!(expired: false, workflow_run: { id: 999 })
    expect { deploy.run }.to raise_error(Staging::Error, /does not match/)
    expect(dispatches).to be_empty
  end

  it "cancels on a different attempt or EOF without dispatching" do
    input.string = "deploy 123-1\n"
    expect { deploy.run }.to raise_error(Staging::Error, /cancelled/)
    expect { invoke }.to raise_error(SystemExit).and output(/No workflow was dispatched/).to_stderr
    expect(dispatches).to be_empty
  end

  it "recovers from an initial lookup 404 without another confirmation or production dispatch" do
    allow(Kernel).to receive(:sleep)
    allow(Open3).to receive(:capture3).with(*lookup_command).and_return(lookup_response(404), lookup_response(200))
    deploy.run

    expect(dispatches.size).to eq(1)
    expect(Open3).to have_received(:capture3).with(*lookup_command).twice
    expect(Kernel).to have_received(:system).with("gh", "run", "watch", "456", any_args).once
    expect(console.string).to include("Production deployment completed")
  end

  it "does not report success or retry if the workflow fails" do
    allow(Kernel).to receive(:system).and_return(false)
    expect { deploy.run }.to raise_error(Staging::Error, %r{actions/runs/456})
    expect(dispatches.size).to eq(1)
    expect(Kernel).to have_received(:system).once
    expect(console.string).not_to include("completed")
  end
end
