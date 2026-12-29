# frozen_string_literal: true

require "open3"

# A newly dispatched Actions run can take a few seconds to become visible to gh.
class Staging::RunWatcher
  def initialize(id, output)
    @url = "#{Staging::CLI::RUNS_URL}/#{id}"
    @command = ["gh", "run", "watch", id.to_s, "--repo", "github.com/#{Staging::CLI::REPOSITORY}",
                "--exit-status", "--compact"]
    @output = output
  end

  def watch
    @output.puts "Watching #{@url}"
    delays = [2, 4, 8]
    loop do
      result = watch_once
      return if result == :success
      break unless result == :not_found && delays.any?

      delay = delays.shift
      @output.puts "Run not yet visible. Retrying the same watch in #{delay}s."
      Kernel.sleep(delay)
    end

    raise Staging::Error, "Could not confirm success. Check #{@url} before retrying."
  end

  private

  def watch_once
    Open3.popen2e(*@command) do |input, stream, process|
      input.close
      first = stream.gets
      @output.write(first) if first
      stream.each_line { |line| @output.write(line) }
      next :success if process.value.success?

      first&.start_with?("failed to get run: HTTP 404:") ? :not_found : :failed
    end
  end
end
