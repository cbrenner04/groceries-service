# frozen_string_literal: true

require_relative "../staging"

namespace :staging do
  {
    up: "Provision disposable AWS staging and wait for readiness",
    status: "Show the current staging workflow, host and expiry",
    authorize: "Replace staging SSH access with your public IPv4",
    down: "Stop the current disposable staging run and wait for cleanup"
  }.each do |action, description|
    desc description
    # rubocop:disable-next Rails/RakeEnvironment -- Only the local CLI is needed.
    task action do
      Staging.new.run(action)
    rescue Staging::Error => e
      abort e.message
    end
  end
end
