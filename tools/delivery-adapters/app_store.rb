# App Store Connect operations for the administrator-installed Python adapter.

require "digest"
require "json"
require "pathname"

module AppLoopStore
  def self.trusted_file(path)
    file = Pathname.new(path)
    raise "Install under administrator control" unless file.absolute? && file.realpath == file && file.file?

    file.ascend do |entry|
      info = entry.lstat
      raise "Untrusted administrator file" if info.uid != 0 || (info.mode & 0o022) != 0 || info.symlink?
    end
    file
  end

  class Session
    IOS = "IOS"

    def initialize(api, config, context)
      @api = api
      @config = config
      @context = context
      @version = context.fetch("version")
      @number = context.fetch("build")
      request = context.fetch("request")
      raise "App or destination mismatch" unless config.fetch("kind") == "app-store-connect" &&
                                                request.fetch("mode") == "production" &&
                                                request.fetch("platform") == "ios" &&
                                                %w[bundleId destination certificateSha256].all? { |field| request.fetch(field) == config.fetch(field) }

      @app = api::App.get(app_id: config.fetch("appId"), includes: nil)
      raise "App mismatch" unless @app && @app.id == config.fetch("appId") && @app.bundle_id == config.fetch("bundleId")

      @stage = request.fetch("stage")
    end

    def matching_builds
      @api::Build.all(app_id: @app.id, version: @version, build_number: @number, platform: IOS)
    end

    def build
      builds = matching_builds
      return nil unless builds.size == 1

      exact = builds.first
      return nil unless exact.app_id == @app.id && exact.app_version == @version && exact.version == @number &&
                        exact.platform == IOS && exact.processing_state == "VALID" && exact.expired == false

      return nil if @stage != "upload" && exact.id != @context.fetch("buildId")

      exact
    end

    def beta_group
      groups = @app.get_beta_groups
      raise "Automatic TestFlight distribution is enabled or unknown" unless groups.all? { |group| group.has_access_to_all_builds == false }

      target = groups.find { |group| group.id == @config.fetch("betaGroupId") }
      raise "Expected a manually assigned internal TestFlight group" unless target && target.is_internal_group == true

      target
    end

    def version
      matches = @app.get_app_store_versions(
        filter: { platform: IOS, versionString: @version }, includes: "build,appStoreVersionPhasedRelease"
      ).select { |candidate| candidate.platform == IOS && candidate.version_string == @version }
      raise "Expected one prepared App Store version" unless matches.size == 1

      matches.first
    end

    def preflight
      case @stage
      when "upload"
        beta_group
        deliveries = @api::BuildUpload.all(app_id: @app.id, version: @version, build_number: @number)
        { ready: deliveries.empty? && matching_builds.empty? }
      when "beta"
        exact = build
        group = beta_group
        { ready: !!(exact && exact.ready_for_internal_testing? && group.fetch_builds.none? { |item| item.id == exact.id }) }
      when "publish"
        candidate = version
        exact = build
        group = beta_group
        ready = !!exact && exact.build_beta_detail&.internal_build_state == "IN_BETA_TESTING" &&
                group.fetch_builds.any? { |item| item.id == exact.id } &&
                candidate.app_version_state == "PREPARE_FOR_SUBMISSION" &&
                candidate.release_type == "AFTER_APPROVAL" && candidate.app_store_version_phased_release.nil? &&
                @app.get_ready_review_submission(platform: IOS).nil? &&
                @app.get_in_progress_review_submissions(platform: IOS).empty?
        { ready: ready, storeVersionId: candidate.id }
      else
        raise "Unknown release stage"
      end
    end

    def submit(artifact, api_key)
      admission = preflight
      raise "Store preconditions failed" unless admission.fetch(:ready)

      case @stage
      when "upload"
        raise "Artifact digest mismatch" unless artifact &&
                                               Digest::SHA256.file(artifact).hexdigest == @context.fetch("request").fetch("sha256")

        require "pilot"
        require "pilot/options"
        options = FastlaneCore::Configuration.create(
          Pilot::Options.available_options,
          ipa: artifact, api_key_path: api_key.to_s, apple_id: @app.id, app_identifier: @app.bundle_id,
          app_platform: "ios", app_version: @version, build_number: @number, skip_submission: true,
          skip_waiting_for_build_processing: true, distribute_external: false
        )
        Pilot::BuildManager.new.upload(options)
      when "beta"
        exact = build
        raise "Unexpected IPA input or missing build" if artifact || exact.nil?

        exact.add_beta_groups(beta_groups: [beta_group])
      when "publish"
        raise "App Store version changed" if artifact || admission.fetch(:storeVersionId) != @context.fetch("storeVersionId")

        exact = build
        candidate = version
        raise "App Store version changed" unless exact && candidate.id == admission.fetch(:storeVersionId) &&
                                                 candidate.release_type == "AFTER_APPROVAL" && candidate.app_store_version_phased_release.nil? &&
                                                 candidate.app_version_state == "PREPARE_FOR_SUBMISSION"

        candidate.select_build(build_id: exact.id)
        submission = @app.create_review_submission(platform: IOS)
        submission.add_app_store_version_to_review_items(app_store_version_id: candidate.id)

        # Apple applies the review item asynchronously. Submit only after the stage's exact version
        # and build are ready. A failure here leaves the reservation for manual diagnosis.
        ready = 10.times.any? do
          selected = version
          break true if selected.id == candidate.id && selected.app_version_state == "READY_FOR_REVIEW" &&
                        selected.release_type == "AFTER_APPROVAL" && selected.app_store_version_phased_release.nil? &&
                        selected.build&.id == exact.id

          sleep 5
          false
        end
        raise "Review item was not ready" unless ready

        submission.submit_for_review
      end
      { acknowledged: true }
    end

    def confirm
      exact = build
      return {} unless exact

      case @stage
      when "upload"
        { buildId: exact.id }
      when "beta"
        group = beta_group
        return {} unless exact.build_beta_detail&.internal_build_state == "IN_BETA_TESTING" &&
                         group.fetch_builds.any? { |item| item.id == exact.id }

        { buildId: exact.id, groupId: group.id }
      when "publish"
        candidate = version
        return {} unless candidate.id == @context.fetch("storeVersionId") &&
                         candidate.app_version_state == "READY_FOR_DISTRIBUTION" &&
                         candidate.release_type == "AFTER_APPROVAL" && candidate.build&.id == exact.id

        { buildId: exact.id, storeVersionId: candidate.id, released: true }
      end
    end
  end

  def self.run(args)
    command, input, artifact = args
    raise "Invalid store operation" unless [2, 3].include?(args.length) &&
                                          %w[preflight submit confirm].include?(command) &&
                                          (command == "submit" || artifact.nil?)

    script = trusted_file(File.expand_path(__FILE__))
    config = JSON.parse(trusted_file(script.dirname / "adapter.json").read)
    key = trusted_file(config.fetch("apiKey"))
    raise "Credential file is public" unless (key.stat.mode & 0o007).zero?

    gem "fastlane", "= #{config.fetch('fastlaneVersion')}"
    require "fastlane"
    require "spaceship"
    api = Spaceship::ConnectAPI
    token = api::Token.from_json_file(key.to_s)
    raise "Unexpected App Store Connect issuer" unless token.issuer_id == config.fetch("issuerId") && !token.in_house

    api.token = token
    session = Session.new(api, config, JSON.parse(File.read(input)))
    case command
    when "preflight" then session.preflight
    when "submit" then session.submit(artifact, key)
    when "confirm" then session.confirm
    end
  end
end

if $PROGRAM_NAME == __FILE__
  # Fastlane uses stdout for diagnostics. Keep the adapter protocol on a separate fd.
  protocol = STDOUT.dup
  STDOUT.reopen(File::NULL, "w")
  begin
    protocol.puts(JSON.generate(AppLoopStore.run(ARGV)))
  rescue StandardError, LoadError
    abort "AppLoop could not confirm the App Store Connect operation."
  end
end
