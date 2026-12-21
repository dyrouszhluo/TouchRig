import UIKit

@main
final class AppDelegate: UIResponder, UIApplicationDelegate {}

final class SceneDelegate: UIResponder, UIWindowSceneDelegate {
    var window: UIWindow?

    func scene(_ scene: UIScene, willConnectTo session: UISceneSession,
               options connectionOptions: UIScene.ConnectionOptions) {
        guard let scene = scene as? UIWindowScene else { return }
        let window = UIWindow(windowScene: scene)
        window.rootViewController = InputProofController()
        self.window = window
        window.makeKeyAndVisible()
    }
}

final class InputProofController: UIViewController {
    private let field = UITextField()
    private let textResult = UILabel()
    private let swipeResult = UILabel()

    private let sync = UIButton(type: .system)

    private func show(_ state: String) {
        sync.setTitle(state, for: .normal)
        sync.accessibilityIdentifier = state
    }

    @objc private func requestSync() {
        guard let raw = ProcessInfo.processInfo.environment["APPLOOP_TEST_ENDPOINT"],
              let url = URL(string: raw), url.host == "127.0.0.1", url.scheme == "http" else { return }
        show("sending")
        let request = URLRequest(url: url, cachePolicy: .reloadIgnoringLocalCacheData, timeoutInterval: 5)
        URLSession.shared.dataTask(with: request) { _, response, error in
            DispatchQueue.main.async {
                if (error as? URLError)?.code == .cannotConnectToHost {
                    UserDefaults.standard.set(true, forKey: "pending")
                    self.show("saved-locally")
                } else if (response as? HTTPURLResponse)?.statusCode == 204 {
                    UserDefaults.standard.removeObject(forKey: "pending")
                    self.show("synced")
                } else {
                    self.show("unexpected-response")
                }
            }
        }.resume()
    }

    override func viewDidLoad() {
        super.viewDidLoad()
        view.backgroundColor = .systemBackground

        field.accessibilityIdentifier = "sample-field"
        field.placeholder = "Synthetic text"
        field.borderStyle = .roundedRect
        field.autocorrectionType = .no
        field.autocapitalizationType = .none
        field.addTarget(self, action: #selector(checkText), for: .editingChanged)

        textResult.text = "Exact sample received"
        textResult.accessibilityIdentifier = "text-matched"
        textResult.isAccessibilityElement = true
        textResult.isHidden = true

        let swipeSurface = UIButton(type: .system)
        swipeSurface.accessibilityIdentifier = "swipe-surface"
        swipeSurface.setTitle("Swipe up here", for: .normal)
        swipeSurface.backgroundColor = .secondarySystemBackground
        let swipe = UISwipeGestureRecognizer(target: self, action: #selector(receivedSwipe))
        swipe.direction = .up
        swipeSurface.addGestureRecognizer(swipe)

        swipeResult.text = "Swipe-up received"
        swipeResult.accessibilityIdentifier = "swipe-received"
        swipeResult.isAccessibilityElement = true
        swipeResult.isHidden = true

        let stack = UIStackView(arrangedSubviews: [field, textResult, swipeSurface, swipeResult])
        if ProcessInfo.processInfo.environment["APPLOOP_TEST_ENDPOINT"] != nil {
            sync.addTarget(self, action: #selector(requestSync), for: .touchUpInside)
            show(UserDefaults.standard.bool(forKey: "pending") ? "retry-sync" : "save")
            stack.addArrangedSubview(sync)
        }
        stack.axis = .vertical
        stack.spacing = 16
        stack.translatesAutoresizingMaskIntoConstraints = false
        view.addSubview(stack)
        NSLayoutConstraint.activate([
            stack.topAnchor.constraint(equalTo: view.safeAreaLayoutGuide.topAnchor, constant: 24),
            stack.leadingAnchor.constraint(equalTo: view.layoutMarginsGuide.leadingAnchor),
            stack.trailingAnchor.constraint(equalTo: view.layoutMarginsGuide.trailingAnchor),
            field.heightAnchor.constraint(equalToConstant: 44),
            swipeSurface.heightAnchor.constraint(equalToConstant: 180),
        ])
    }

    @objc private func checkText() {
        let matched = field.text == "sample 42"
        textResult.isHidden = !matched
        if matched { field.resignFirstResponder() }
    }

    @objc private func receivedSwipe() {
        swipeResult.isHidden = false
    }
}
