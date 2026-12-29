# frozen_string_literal: true

require "ipaddr"
require "time"

# Local operator commands for the disposable AWS staging workflows.
class Staging
  require_relative "staging/cli"

  class Error < StandardError; end

  FRONTEND = "https://staging.groceries-app.com"
  RUN_ID = /\A[1-9]\d{0,29}-[1-9]\d{0,8}\z/
  NONPUBLIC = %w[
    0.0.0.0/8 10.0.0.0/8 100.64.0.0/10 127.0.0.0/8 169.254.0.0/16 172.16.0.0/12
    192.0.0.0/24 192.0.2.0/24 192.168.0.0/16 198.18.0.0/15 198.51.100.0/24
    203.0.113.0/24 224.0.0.0/3
  ].map { |network| IPAddr.new(network) }.freeze

  Host = Data.define(:run_id, :state, :expiry) do
    def active?
      state == "running" && expiry > Time.now.utc
    end
  end

  def initialize(env: ENV, output: $stdout, cli: CLI.new(output))
    @env = env
    @output = output
    @cli = cli
  end

  def active_run_id
    host = discover
    return host.run_id if host&.active?

    raise Error, "No active staging host. Set STAGING_RUN_ID to the tested run and attempt, e.g. 123456789-1."
  end

  def run(action)
    @cli.authenticate
    workflow = @cli.active_workflow
    raise Error, "Staging workflow already #{workflow}" if workflow && action != :status

    @output.puts "Staging workflow #{workflow}" if workflow
    host = discover
    case action
    when :status then status(host)
    when :up then up(host)
    when :authorize then authorize(host)
    when :down then down(host)
    end
  rescue JSON::ParserError, KeyError, TypeError, ArgumentError
    raise Error, "Invalid staging metadata. Check GitHub Actions and Lightsail before retrying."
  end

  private

  def discover
    hosts = @cli.instances.select { |instance| instance.fetch("name").start_with?("groceries-staging-") }
    raise Error, "Multiple staging hosts. Check Lightsail before proceeding." if hosts.size > 1

    host = identify(hosts.first) if hosts.any?
    if @env["STAGING_RUN_ID"] && @env["STAGING_RUN_ID"] != host&.run_id
      raise Error, "STAGING_RUN_ID does not match the current staging host."
    end

    host
  end

  def identify(instance)
    tags = instance.fetch("tags").to_h { |tag| [tag.fetch("key"), tag.fetch("value")] }
    run_id = tags.fetch("groceries-run-id")
    unless RUN_ID.match?(run_id) && instance.fetch("name") == "groceries-staging-#{run_id}" &&
           tags.fetch("groceries-environment") == "disposable-staging" && tags.size == instance.fetch("tags").size
      raise Error, "Cannot verify disposable staging ownership."
    end

    expiry = Time.iso8601(tags.fetch("groceries-expires-at"))
    Host.new(run_id, instance.fetch("state").fetch("name"), expiry)
  end

  def status(host)
    return @output.puts "No staging host found in this AWS account." unless host

    @output.puts "Staging #{host.run_id} is #{host.state}. Expiry #{host.expiry.utc.iso8601}"
    @output.puts FRONTEND if host.active?
  end

  def up(host)
    if host
      status(host)
      raise Error, "Existing host is inactive. Use staging:down before staging:up." unless host.active?

      return @output.puts "Keeping existing deployment. Use staging:authorize to update SSH access."
    end

    inputs = provision_inputs
    id = @cli.dispatch("run-staging", inputs)
    return @output.puts "Noninteractive staging completed and cleaned up." unless inputs[:interactive]

    created = discover
    unless created&.active? && created.run_id.start_with?("#{id}-")
      raise Error, "Could not confirm the retained host for run #{id}. Check staging:status."
    end

    status(created)
  end

  def provision_inputs
    bundle = @env.fetch("STAGING_BUNDLE", "micro_3_0")
    raise Error, "STAGING_BUNDLE must be micro_3_0 or nano_3_0." unless %w[micro_3_0 nano_3_0].include?(bundle)

    interactive = enabled?("STAGING_INTERACTIVE")
    ssh = interactive && enabled?("STAGING_SSH")
    { ref: @env.fetch("STAGING_REF", ""), interactive:, bundle:, local_ssh_ipv4: ssh ? operator_ip : "" }
  end

  def enabled?(key)
    value = @env.fetch(key, "true")
    raise Error, "#{key} must be true or false." unless %w[true false].include?(value)

    value == "true"
  end

  def operator_ip
    value = @env.fetch("STAGING_IPV4") { @cli.public_ip }
    ip = IPAddr.new(value)
    return value if ip.ipv4? && ip.to_s == value && NONPUBLIC.none? { |network| network.include?(ip) }

    raise Error, "STAGING_IPV4 must be a single public IPv4."
  rescue IPAddr::Error
    raise Error, "STAGING_IPV4 must be a single public IPv4."
  end

  def authorize(host)
    raise Error, "No active staging host. Check staging:status." unless host&.active?

    @cli.dispatch("manage-staging", action: "authorize", run_id: host.run_id, operator_ipv4: operator_ip)
    @output.puts "Authorized SSH for staging #{host.run_id}."
  end

  def down(host)
    return status(nil) unless host

    @output.puts "Stopping staging #{host.run_id}."
    @cli.dispatch("manage-staging", action: "stop", run_id: host.run_id)
    @output.puts "Stopped staging #{host.run_id}."
  end
end
