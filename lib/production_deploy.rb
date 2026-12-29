# frozen_string_literal: true

require_relative "staging"

# Promote a specific tested staging artifact through the protected production workflow.
class ProductionDeploy
  def initialize(env: ENV, input: $stdin, output: $stdout, cli: Staging::CLI.new(output))
    @env = env
    @input = input
    @output = output
    @cli = cli
  end

  def run
    @cli.authenticate
    check_deployment
    run_id = @env.fetch("STAGING_RUN_ID") { Staging.new(env: @env, cli: @cli).active_run_id }
    release = @cli.staging_release(run_id)
    confirm(run_id, release)
    check_deployment
    @cli.dispatch("deploy-aws-release", target: "production", staging_run_id: run_id, confirm_local_e2e_passed: true)
    @output.puts "Production deployment completed for staging #{run_id}."
  rescue JSON::ParserError, KeyError, TypeError, ArgumentError
    raise Staging::Error, "Invalid release metadata. Check GitHub Actions and the staging run ID."
  end

  private

  def check_deployment
    workflow = @cli.active_workflow(production: true)
    raise Staging::Error, "Production deployment already #{workflow}" if workflow
  end

  def confirm(run_id, release)
    @output.puts <<~PROMPT
      Promote staging #{run_id} to PRODUCTION
      Service commit  #{release.fetch('service_commit')}
      Artifact ID     #{release.fetch('release_artifact_id')}
      Release SHA-256 #{release.fetch('release_sha256')}

      Compare these values with your local E2E results.
      If the full suite passed for this release, type "deploy #{run_id}" to deploy it to production.
    PROMPT
    @output.flush
    return if @input.gets&.chomp == "deploy #{run_id}"

    raise Staging::Error, "Production deployment cancelled. No workflow was dispatched."
  end
end
