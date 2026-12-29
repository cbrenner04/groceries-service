# frozen_string_literal: true

require_relative "../production_deploy"

namespace :production do
  desc "Confirm local E2E results and promote the tested staging release to AWS production"
  task deploy: :environment do
    ProductionDeploy.new.run
  rescue Staging::Error => e
    abort e.message
  end
end
