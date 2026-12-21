#if DEBUG
import UIKit

/// A synthetic account flow with its own state and an explicitly injected test transport.
final class RuntimeDemo: UIView {
    private enum ProfileResult: String, CaseIterable {
        case idle, success, http500 = "http-500", timeout, mockMiss = "mock-miss"
    }

    private enum DemoError: Error { case loginRequired }

    private static let aliases = ["demo-a", "demo-b"]
    private static let routes = ["home", "profile", "settings"]
    private static let resultKey = "AppLoopRuntimeDemo.profileResult"
    private let runtime = RuntimeKit()
    private var login = RuntimeLoginStatus.signedOut
    private var alias: String?
    private var route = "home"
    private var profileResult: ProfileResult {
        get {
            UserDefaults.standard.string(forKey: Self.resultKey).flatMap(ProfileResult.init(rawValue:)) ?? .idle
        }
        set { UserDefaults.standard.set(newValue.rawValue, forKey: Self.resultKey) }
    }
    private let status = UILabel()
    private let menu = UIButton(type: .system)

    static func start() -> RuntimeDemo? {
        guard ProcessInfo.processInfo.environment["APPLOOP_RUNTIME"] == "1" else { return nil }
        let demo = RuntimeDemo()
        return (try? demo.runtime.startIfEnabled()) == true ? demo : nil
    }

    private init() {
        super.init(frame: .zero)
        buildLayout()
        reset()
        registerRuntime()
    }

    required init?(coder: NSCoder) { fatalError("Use start()") }

    private func registerRuntime() {
        let aliases = Set(Self.aliases)
        let routes = Set(Self.routes)
        let outcomes = Set(ProfileResult.allCases.map(\.rawValue))
        let statuses = Set([RuntimeLoginStatus.signedOut, .signedIn, .expired].map(\.rawValue))
        runtime.observeLogin(aliases: aliases) { [weak self] in
            guard let self else { return (.unknown, nil) }
            return (self.login, self.alias)
        }
        runtime.observeRoute(identifiers: routes) { [weak self] in self?.route }
        runtime.observeStorage("profileResult", as: .symbol(outcomes)) { [weak self] in
            self.map { .symbol($0.profileResult.rawValue) }
        }
        runtime.registerLog("login.changed", fields: ["status": .symbol(statuses), "alias": .symbol(aliases)])
        runtime.registerLog("route.changed", fields: ["route": .symbol(routes)])
        runtime.registerLog("profile.fetched", fields: ["result": .symbol(outcomes)])
        runtime.registerEndpoint("profile", successBody: Data(#"{"displayName":"Demo Profile"}"#.utf8))
        runtime.registerAction("login", arguments: ["alias": aliases]) { [weak self] in
            self?.signIn($0["alias"])
        }
        runtime.registerAction("switch-account", arguments: ["alias": aliases]) { [weak self] in
            self?.signIn($0["alias"])
        }
        runtime.registerAction("logout") { [weak self] _ in self?.changeLogin(.signedOut) }
        runtime.registerAction("expire") { [weak self] _ in self?.expire() }
        runtime.registerAction("route", arguments: ["route": routes]) { [weak self] in
            if let route = $0["route"] { self?.open(route) }
        }
        runtime.registerAction("fetch-profile") { [weak self] _ in try self?.fetchProfile() }
        runtime.registerReset { [weak self] in self?.reset() }
    }

    private func signIn(_ alias: String?) {
        changeLogin(.signedIn, alias: alias)
    }

    private func expire() {
        guard login == .signedIn else { return }
        changeLogin(.expired, alias: alias)
    }

    private func changeLogin(_ next: RuntimeLoginStatus, alias: String? = nil) {
        login = next
        self.alias = alias
        profileResult = .idle
        var fields: [String: RuntimeValue] = ["status": .symbol(login.rawValue)]
        if let alias { fields["alias"] = .symbol(alias) }
        runtime.log("login.changed", fields: fields)
        open(next == .signedIn ? "profile" : "home")
    }

    private func open(_ route: String) {
        self.route = route
        runtime.log("route.changed", fields: ["route": .symbol(route)])
        render()
    }

    private func fetchProfile() throws {
        guard login == .signedIn else { throw DemoError.loginRequired }
        let observation = runtime.beginNetwork("profile")
        switch runtime.response(for: "profile") {
        case .response(let status, let body):
            runtime.finishNetwork(observation, completion: .httpStatus(status), mockMatched: true)
            profileResult = status == 200 && (try? JSONDecoder().decode(Profile.self, from: body)) != nil
                ? .success : .http500
        case .timeout:
            runtime.finishNetwork(observation, completion: .transportFailure, mockMatched: true)
            profileResult = .timeout
        case .denied:
            runtime.finishNetwork(observation, completion: .transportFailure, mockMatched: false)
            profileResult = .mockMiss
        }
        runtime.log("profile.fetched", level: profileResult == .success ? .info : .warning,
                    fields: ["result": .symbol(profileResult.rawValue)])
        render()
    }

    private struct Profile: Decodable { let displayName: String }

    private func reset() {
        login = .signedOut
        alias = nil
        route = "home"
        profileResult = .idle
        render()
    }

    private func buildLayout() {
        status.font = .monospacedSystemFont(ofSize: 11, weight: .medium)
        status.numberOfLines = 2
        status.adjustsFontSizeToFitWidth = true
        status.minimumScaleFactor = 0.75
        status.accessibilityIdentifier = "runtimeDemoStatus"
        menu.setTitle("Runtime", for: .normal)
        menu.accessibilityIdentifier = "runtimeDemoMenu"
        menu.showsMenuAsPrimaryAction = true
        menu.setContentCompressionResistancePriority(.required, for: .horizontal)
        let signIn = Self.aliases.map { alias in
            UIAction(title: "Use \(alias)") { [weak self] _ in self?.signIn(alias) }
        }
        let routes = Self.routes.map { route in
            UIAction(title: route.capitalized) { [weak self] _ in self?.open(route) }
        }
        menu.menu = UIMenu(children: signIn + [
            UIAction(title: "Expire session") { [weak self] _ in self?.expire() },
            UIAction(title: "Sign out") { [weak self] _ in self?.changeLogin(.signedOut) },
            UIMenu(title: "Open route", children: routes),
            UIAction(title: "Fetch profile") { [weak self] _ in
                do {
                    try self?.fetchProfile()
                } catch {
                    self?.status.text = "Sign in to fetch a profile."
                }
            }
        ])
        let row = UIStackView(arrangedSubviews: [status, menu])
        row.alignment = .center
        row.spacing = 10
        row.translatesAutoresizingMaskIntoConstraints = false
        backgroundColor = .secondarySystemBackground
        layer.cornerRadius = 12
        addSubview(row)
        NSLayoutConstraint.activate([
            row.leadingAnchor.constraint(equalTo: leadingAnchor, constant: 12),
            row.trailingAnchor.constraint(equalTo: trailingAnchor, constant: -12),
            row.topAnchor.constraint(equalTo: topAnchor),
            row.bottomAnchor.constraint(equalTo: bottomAnchor),
            menu.heightAnchor.constraint(greaterThanOrEqualToConstant: 44)
        ])
    }

    private func render() {
        let account = alias.map { " · \($0)" } ?? ""
        status.text = "\(login.rawValue)\(account) · \(route)\nProfile · \(profileResult.rawValue)"
    }
}
#endif
