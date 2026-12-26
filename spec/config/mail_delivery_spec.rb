# frozen_string_literal: true

require "rails_helper"

RSpec.describe "Production mail delivery" do # rubocop:disable RSpec/DescribeClass
  subject(:mail_config) { configuration.action_mailer }

  let(:configuration) { Rails::Application::Configuration.new(Rails.root) }
  let(:application) { instance_double(Rails::Application, config: configuration) }
  let(:database_url) { "postgresql:///groceries" }
  let(:smtp_env) { {} }
  let(:mailgun_env) do
    {
      "MAILGUN_SMTP_PORT" => "587",
      "MAILGUN_SMTP_SERVER" => "mailgun.example",
      "MAILGUN_SMTP_LOGIN" => "mailgun-user",
      "MAILGUN_SMTP_PASSWORD" => "mailgun-password"
    }
  end

  before do
    settings = {
      "SMTP_ADDRESS" => nil, "SMTP_PORT" => nil, "SMTP_USERNAME" => nil, "SMTP_PASSWORD" => nil,
      "STAGING_SMTP_ADDRESS" => nil, "STAGING_SMTP_PORT" => nil,
      "DATABASE_URL" => database_url, "RAILS_LOG_TO_STDOUT" => nil
    }.merge(mailgun_env, smtp_env)
    allow(ENV).to receive(:[]).and_call_original
    settings.each { |key, value| allow(ENV).to receive(:[]).with(key).and_return(value) }

    # Railtie configuration stores these option groups globally by default.
    allow(configuration).to receive_messages(
      action_mailer: ActiveSupport::OrderedOptions.new,
      active_record: ActiveSupport::OrderedOptions.new,
      active_support: ActiveSupport::OrderedOptions.new,
      client: ActiveSupport::OrderedOptions.new.tap { |client| client[:url] = "https://groceries-app.com" },
      i18n: ActiveSupport::OrderedOptions.new,
      lograge: ActiveSupport::OrderedOptions.new
    )
    allow(Rails.application).to receive(:configure) do |&block|
      application.instance_eval(&block)
    end
    load Rails.root.join("config/environments/production.rb")
  end

  it "preserves Heroku's Mailgun settings, sender and links" do
    expect(mail_config).to have_attributes(delivery_method: :smtp, perform_deliveries: true)
    expect(mail_config.smtp_settings).to eq(
      port: "587", address: "mailgun.example", user_name: "mailgun-user",
      password: "mailgun-password", domain: "groceries-app.com", authentication: :plain
    )
    expect(mail_config.default_url_options).to eq(host: "groceries-app.com", protocol: "https")
    expect(configuration.client[:url]).to eq("https://groceries-app.com")
    expect(Devise.mailer_sender).to eq("do-not-reply@groceries-app.com")
    expect(ApplicationMailer.default_params[:from]).to eq("no-reply@groceries-app.com")
  end

  context "with provider-neutral production settings" do
    let(:smtp_env) do
      {
        "SMTP_ADDRESS" => "smtp.example", "SMTP_PORT" => "2525",
        "SMTP_USERNAME" => "smtp-user", "SMTP_PASSWORD" => "smtp-password"
      }
    end

    it "uses the explicit provider settings" do
      expect(mail_config.smtp_settings).to include(
        address: "smtp.example", port: "2525", user_name: "smtp-user", password: "smtp-password"
      )
    end
  end

  context "when running on a disposable staging host" do
    let(:database_url) { "postgresql:///groceries_staging_example?host=/var/run/postgresql" }

    it "disables delivery until the sink is configured" do
      expect(mail_config.perform_deliveries).to be(false)
    end

    context "with an external SMTP address in the sink settings" do
      let(:smtp_env) { { "STAGING_SMTP_ADDRESS" => "smtp.example", "STAGING_SMTP_PORT" => "1025" } }

      it "disables delivery and retains only the local destination" do
        expect(mail_config.perform_deliveries).to be(false)
        expect(mail_config.smtp_settings).to eq(address: "127.0.0.1", port: 1025, enable_starttls_auto: false)
      end
    end

    context "with the loopback mail sink configured" do
      let(:smtp_env) do
        {
          "STAGING_SMTP_ADDRESS" => "127.0.0.1", "STAGING_SMTP_PORT" => "1025",
          "SMTP_ADDRESS" => "smtp.example", "SMTP_PORT" => "2525",
          "SMTP_USERNAME" => "smtp-user", "SMTP_PASSWORD" => "smtp-password"
        }
      end

      it "enables delivery without reusing Mailgun settings" do
        expect(mail_config.perform_deliveries).to be(true)
        expect(mail_config.smtp_settings).to eq(address: "127.0.0.1", port: 1025, enable_starttls_auto: false)
      end

      it "renders invitation and reset links for staging" do
        allow(Rails.configuration).to receive(:client).and_return(configuration.client)
        allow(Devise::Mailer).to receive(:default_url_options).and_return(mail_config.default_url_options)
        user = build_stubbed(:user, email: "recipient@example.test")
        invite = Devise::Mailer.invitation_instructions(user, "invite-token").message
        reset = Devise::Mailer.reset_password_instructions(
          user, "reset-token", "redirect-url" => "https://staging.groceries-app.com/"
        ).message

        expect(invite.html_part.decoded).to include(
          "https://staging.groceries-app.com/users/invitation/accept?invitation_token=invite-token"
        )
        reset_link = URI(Nokogiri::HTML.fragment(reset.body.decoded).at_css("a")["href"])
        expect(reset_link.to_s).to start_with("https://api-staging.groceries-app.com/auth/password/edit?")
        expect(Rack::Utils.parse_query(reset_link.query)).to include("redirect_url" => "https://staging.groceries-app.com/")
      end
    end
  end
end
