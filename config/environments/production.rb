Rails.application.configure do
  config.cache_classes = true
  config.eager_load = true
  config.consider_all_requests_local = false
  config.public_file_server.enabled = ENV['RAILS_SERVE_STATIC_FILES'].present?
  config.force_ssl = true
  config.log_level = :info
  config.log_tags = [ :request_id ]
  config.action_mailer.perform_caching = false
  config.i18n.fallbacks = true
  config.active_support.deprecation = :notify
  config.log_formatter = ::Logger::Formatter.new
  if ENV["RAILS_LOG_TO_STDOUT"].present?
    logger           = ActiveSupport::Logger.new(STDOUT)
    logger.formatter = config.log_formatter
    config.logger    = ActiveSupport::TaggedLogging.new(logger)
  end
  config.active_record.dump_schema_after_migration = false
  config.action_mailer.delivery_method = :smtp
  # Disposable hosts use the run-specific local database created by staging setup.
  staging = ENV["DATABASE_URL"].to_s.start_with?("postgresql:///groceries_staging_")
  if staging
    sink_ready = ENV["STAGING_SMTP_ADDRESS"] == "127.0.0.1" && ENV["STAGING_SMTP_PORT"] == "1025"
    config.action_mailer.perform_deliveries = sink_ready
    config.action_mailer.smtp_settings = {
      address: "127.0.0.1",
      port: 1025,
      enable_starttls_auto: false
    }
  else
    config.action_mailer.perform_deliveries = true
    config.action_mailer.smtp_settings = {
      port: ENV["SMTP_PORT"].presence || ENV["MAILGUN_SMTP_PORT"],
      address: ENV["SMTP_ADDRESS"].presence || ENV["MAILGUN_SMTP_SERVER"],
      user_name: ENV["SMTP_USERNAME"].presence || ENV["MAILGUN_SMTP_LOGIN"],
      password: ENV["SMTP_PASSWORD"].presence || ENV["MAILGUN_SMTP_PASSWORD"],
      domain: "groceries-app.com",
      authentication: :plain
    }
  end

  config.client[:url] = "https://staging.groceries-app.com" if staging
  config.action_mailer.default_url_options = {
    host: staging ? "api-staging.groceries-app.com" : "groceries-app.com",
    protocol: "https"
  }
  config.lograge.enabled = true
  config.lograge.custom_options = lambda do |event|
    exceptions = %w(controller action format id)
    {
      params: event.payload[:params].except(*exceptions)
    }
  end
  config.middleware.insert_before 0, Rack::Cors do
    allow do
      origins 'https://groceries-app.com', 'https://staging.groceries-app.com', 'https://www.groceries-app.com'
      resource '*',
        headers: :any,
        expose: ['access-token', 'expiry', 'token-type', 'uid', 'client'],
        methods: [:get, :post, :patch, :put, :delete, :options]
    end
  end
end
