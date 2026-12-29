# frozen_string_literal: true

require "rails_helper"
require "rake"
require_relative "../../lib/staging"

RSpec.describe Staging do
  subject(:staging) { described_class.new(env:, output: console, cli:) }

  let(:env) { {} }
  let(:console) { StringIO.new }
  let(:cli) { described_class::CLI.new(console) }
  let(:dispatches) { [] }
  let(:runs) { [] }
  let(:instances) { [] }
  let(:dispatch_response) { { workflow_run_id: 123 } }
  let(:success) { instance_double(Process::Status, success?: true) }
  let(:lookup_codes) { [] }
  let(:lookups) { [] }
  let(:delays) { [] }
  let(:expiry) { 1.day.from_now.utc.iso8601 }
  let(:host) do
    { "name" => "groceries-staging-123-2", "state" => { "name" => "running" },
      "tags" => [{ "key" => "groceries-environment", "value" => "disposable-staging" },
                 { "key" => "groceries-run-id", "value" => "123-2" },
                 { "key" => "groceries-expires-at", "value" => expiry }] }
  end

  before do
    allow(Kernel).to receive(:sleep) { |seconds| delays << seconds }
    allow(Kernel).to receive(:system).and_return(true)
    allow(Open3).to receive(:capture3) do |*args, stdin_data:|
      result = case args.first
               when "gh" then github_response(args, stdin_data)
               when "aws" then JSON.generate(instances:)
               when "curl" then "8.8.8.8\n"
               end
      [result, "", success]
    end
    allow(Open3).to receive(:capture3).with("gh", "api", "--hostname", "github.com", anything,
                                            "--include", "--silent") do |*args|
      lookups << args.fetch(4)
      code = lookup_codes.shift || 200
      ["HTTP/2.0 #{code}\r\n", "gh: raw error (HTTP #{code})", instance_double(Process::Status, success?: code == 200)]
    end
  end

  def github_response(args, input)
    return "" if args[1] == "auth"

    path = args.fetch(4).delete_prefix("repos/cbrenner04/groceries-service")
    case path
    when "" then JSON.generate(default_branch: "main")
    when %r{\A/actions/runs\?} then JSON.generate(workflow_runs: runs)
    when %r{/dispatches\z} then dispatch(path, JSON.parse(input))
    end
  end

  def dispatch(path, request)
    expect(request.fetch("inputs").values).to all(be_a(String))
    dispatches << [path, request]
    instances << host if path.include?("run-staging") && request.dig("inputs", "interactive") == "true"
    JSON.generate(dispatch_response)
  end

  def invoke(action)
    allow(described_class).to receive(:new).and_return(staging)
    Rake.with_application do
      load Rails.root.join("lib/tasks/staging.rake")
      Rake::Task["staging:#{action}"].invoke
    end
  end

  it "provisions on the default branch with local SSH and watches the exact dispatch" do
    invoke(:up)

    inputs = { "ref" => "", "bundle" => "micro_3_0", "interactive" => "true", "local_ssh_ipv4" => "8.8.8.8" }
    request = { "ref" => "main", "inputs" => inputs }
    expect(dispatches).to eq([["/actions/workflows/run-staging.yml/dispatches", request]])
    expect(Kernel).to have_received(:system).with(
      "gh", "run", "watch", "123", "--repo", "github.com/cbrenner04/groceries-service", "--exit-status", "--compact"
    )
    expect(console.string).to include("123-2", expiry, "https://staging.groceries-app.com")
  end

  it "keeps the workflow on the default branch when selecting a browser-only release" do
    env.merge!("STAGING_REF" => "my-branch", "STAGING_BUNDLE" => "nano_3_0", "STAGING_SSH" => "false")
    staging.run(:up)

    request = dispatches.first.last
    expect(request["ref"]).to eq("main")
    expect(request["inputs"]).to include("ref" => "my-branch", "bundle" => "nano_3_0", "local_ssh_ipv4" => "")
    expect(Open3).not_to have_received(:capture3).with("curl", any_args)
  end

  it "supports noninteractive cleanup without claiming a retained URL" do
    env["STAGING_INTERACTIVE"] = "false"
    staging.run(:up)

    expect(dispatches.first.last["inputs"]).to include("interactive" => "false", "local_ssh_ipv4" => "")
    expect(console.string).to include("cleaned up")
    expect(console.string).not_to include(described_class::FRONTEND)
  end

  it "reports a busy workflow without dispatching a competing run" do
    runs << { path: ".github/workflows/run-staging.yml", status: "queued", id: 456 }
    invoke(:status)

    expect(console.string).to include("queued", "actions/runs/456")
    expect { staging.run(:up) }.to raise_error(Staging::Error, /already queued/)
    expect(dispatches).to be_empty
  end

  it "does not redeploy over an existing host" do
    instances << host
    staging.run(:up)
    expect(console.string).to include("Keeping existing deployment", "123-2")
    expect(dispatches).to be_empty
  end

  it "blocks staging changes during a disposable rehearsal and ignores production runs" do
    runs << { path: ".github/workflows/deploy-aws-release.yml", id: 111, status: "waiting",
              display_title: "Deploy AWS release (production · 123-2)" }
    runs << { path: ".github/workflows/deploy-aws-release.yml", id: 222, status: "in_progress",
              display_title: "Deploy AWS release (disposable-rehearsal · 123-2)" }
    expect { staging.run(:down) }.to raise_error(Staging::Error, %r{actions/runs/222})
    expect(dispatches).to be_empty
  end

  it "authorizes only the selected IPv4 for the discovered attempt" do
    instances << host
    env["STAGING_IPV4"] = "1.1.1.1"
    invoke(:authorize)

    inputs = { "action" => "authorize", "run_id" => "123-2", "operator_ipv4" => "1.1.1.1" }
    request = { "ref" => "main", "inputs" => inputs }
    expect(dispatches.first).to eq(["/actions/workflows/manage-staging.yml/dispatches", request])
    expect(Open3).not_to have_received(:capture3).with("curl", any_args)
  end

  it "stops the exact host without an operator IP and watches the management run" do
    instances << host
    env["STAGING_RUN_ID"] = "123-2"
    dispatch_response[:workflow_run_id] = 789
    invoke(:down)

    expect(dispatches.first.last["inputs"]).to eq("action" => "stop", "run_id" => "123-2")
    expect(Kernel).to have_received(:system).with("gh", "run", "watch", "789", any_args)
    expect(console.string).to include("Stopped staging 123-2")
  end

  it "ignores unrelated instances and makes repeated stop a no-op" do
    instances << { "name" => "production" }
    staging.run(:down)
    expect(console.string).to include("No staging host")
    expect { staging.run(:authorize) }.to raise_error(Staging::Error, /No active/)
    expect(dispatches).to be_empty
  end

  it "refuses mismatched, ambiguous or unowned targets" do
    instances << host
    env["STAGING_RUN_ID"] = "123-1"
    expect { staging.run(:down) }.to raise_error(Staging::Error, /STAGING_RUN_ID/)
    env.clear
    instances << host
    expect { staging.run(:down) }.to raise_error(Staging::Error, /Multiple/)
    instances.pop
    host["name"] = "groceries-staging-123-3"
    expect { staging.run(:down) }.to raise_error(Staging::Error, /ownership/)
    host.delete("tags")
    expect { staging.run(:down) }.to raise_error(Staging::Error, /metadata/)
    expect(dispatches).to be_empty
  end

  context "with an expired host" do
    let(:expiry) { 1.hour.ago.utc.iso8601 }

    it "does not reuse it or change its firewall" do
      instances << host
      expect { staging.run(:up) }.to raise_error(Staging::Error, /inactive/)
      expect { staging.run(:authorize) }.to raise_error(Staging::Error, /No active/)
      expect(dispatches).to be_empty
    end
  end

  it "rejects invalid options and nonpublic or malformed addresses before dispatch" do
    %w[STAGING_BUNDLE STAGING_SSH STAGING_INTERACTIVE STAGING_IPV4].each do |key|
      env.replace(key => "invalid")
      expect { staging.run(:up) }.to raise_error(Staging::Error, /#{key}/)
    end
    env["STAGING_IPV4"] = "10.0.0.1"
    expect { staging.run(:up) }.to raise_error(Staging::Error, /public IPv4/)
    expect(dispatches).to be_empty
  end

  it "exits without exposing command output if authentication fails" do
    allow(Open3).to receive(:capture3).and_return(["", "sensitive", instance_double(Process::Status, success?: false)])
    expect { invoke(:up) }.to raise_error(SystemExit).and output(/gh failed.*auth status/).to_stderr
    expect(dispatches).to be_empty
  end

  it "explains missing commands" do
    allow(Open3).to receive(:capture3).and_raise(Errno::ENOENT)
    expect { staging.run(:up) }.to raise_error(Staging::Error, /Install gh/)
  end

  it "distinguishes rejected inputs from authentication errors without echoing command output" do
    failure = instance_double(Process::Status, success?: false)
    allow(Open3).to receive(:capture3).with("gh", "api", any_args, stdin_data: /"inputs"/)
                                      .and_return(["", "sensitive (HTTP 422)", failure])
    expect { staging.run(:up) }.to raise_error(Staging::Error, /HTTP 422.*inputs/) do |error|
      expect(error.message).not_to include("sensitive")
    end
    expect(Kernel).not_to have_received(:system)
  end

  it "does not guess the run ID when GitHub omits it" do
    dispatch_response.clear
    expect { staging.run(:up) }.to raise_error(Staging::Error, /No dispatch ID/)
    expect(Kernel).not_to have_received(:system)
  end

  it "stops before watching when the run lookup is forbidden" do
    lookup_codes << 403
    expect { staging.run(:up) }.to raise_error(Staging::Error, %r{actions/runs/123})
    expect(Kernel).not_to have_received(:system)
    expect(delays).to be_empty
    expect(console.string).not_to include(described_class::FRONTEND)
  end

  it "waits for the dispatched run to become visible before starting the interactive watcher" do
    lookup_codes.push(404, 404, 200)
    staging.run(:up)

    expect(dispatches.size).to eq(1)
    expect(lookups).to eq(["repos/cbrenner04/groceries-service/actions/runs/123?exclude_pull_requests=true"] * 3)
    expect(Kernel).to have_received(:system).with("gh", "run", "watch", "123", any_args).once
    expect(delays).to eq([2, 4])
    expect(console.string).to include("Checking again in 2s", "Checking again in 4s", described_class::FRONTEND)
    expect(console.string).not_to include("404", "raw error")
  end

  it "stops after three retries and links to the original run on persistent 404s" do
    4.times { lookup_codes << 404 }
    expect { staging.run(:up) }.to raise_error(Staging::Error, %r{actions/runs/123})

    expect(dispatches.size).to eq(1)
    expect(lookups.size).to eq(4)
    expect(Kernel).not_to have_received(:system)
    expect(delays).to eq([2, 4, 8])
    expect(console.string).not_to include(described_class::FRONTEND)
  end

  it "does not restart a failed watch after the run is visible" do
    allow(Kernel).to receive(:system).and_return(false)
    expect { staging.run(:up) }.to raise_error(Staging::Error, %r{actions/runs/123})
    expect(lookups.size).to eq(1)
    expect(Kernel).to have_received(:system).once
    expect(delays).to be_empty
  end

  it "checks that the retained host belongs to the dispatched workflow" do
    dispatch_response[:workflow_run_id] = 456
    expect { staging.run(:up) }.to raise_error(Staging::Error, /retained host/)
  end
end
