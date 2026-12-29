# frozen_string_literal: true

require "open3"

# A newly dispatched Actions run can take a few seconds to become visible to gh.
class Staging::RunWatcher
  def initialize(id, output)
    @url = "#{Staging::CLI::RUNS_URL}/#{id}"
    @endpoint = "repos/#{Staging::CLI::REPOSITORY}/actions/runs/#{id}?exclude_pull_requests=true"
    @command = ["gh", "run", "watch", id.to_s, "--repo", "github.com/#{Staging::CLI::REPOSITORY}",
                "--exit-status", "--compact"]
    @output = output
  end

  def watch
    @output.puts "Watching #{@url}"
    wait_for_run
    @output.flush
    return if Kernel.system(*@command)

    raise Staging::Error, "Could not confirm success. Check #{@url} before retrying."
  end

  private

  def wait_for_run
    delays = [2, 4, 8]
    until visible?
      delay = delays.shift
      raise Staging::Error, "Run still not visible. Check #{@url} before retrying." unless delay

      @output.puts "Run not yet visible. Checking again in #{delay}s."
      Kernel.sleep(delay)
    end
  end

  def visible?
    headers, _, status = Open3.capture3("gh", "api", "--hostname", "github.com", @endpoint, "--include", "--silent")
    return true if status.success?
    return false if headers.match?(%r{\AHTTP/\S+ 404\b})

    raise Staging::Error, "Could not look up the dispatched run. Check #{@url} before retrying."
  end
end
