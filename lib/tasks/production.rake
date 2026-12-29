# frozen_string_literal: true

require_relative "../production_deploy"

namespace :production do
  desc "Confirm local E2E results and promote the tested staging release to AWS production"
  # rubocop:disable-next Rails/RakeEnvironment -- Only the local CLI is needed.
  task :deploy do
    ProductionDeploy.new.run
  rescue Staging::Error => e
    abort e.message
  end
end
