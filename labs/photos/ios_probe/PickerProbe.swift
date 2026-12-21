import ImageIO
import Photos
import PhotosUI
import UIKit
import UniformTypeIdentifiers

final class PickerProbe: UIViewController, PHPickerViewControllerDelegate {
    private struct Event: Encodable {
        let action: String
        let directLibraryAuth: String
        let resultCount: Int
        let selectedMarkers: [String]
    }

    private let openPicker = UIButton(type: .system)
    private let status = UILabel()
    private var events: [Event] = []
    private var selectedMarkers: [String] = []

    override func viewDidLoad() {
        super.viewDidLoad()
        view.backgroundColor = .systemBackground

        openPicker.setTitle("Open Photo Picker", for: .normal)
        openPicker.accessibilityIdentifier = "openPhotoPicker"
        openPicker.addTarget(self, action: #selector(presentPicker), for: .touchUpInside)
        status.text = "Ready"
        status.accessibilityIdentifier = "pickerStatus"
        let stack = UIStackView(arrangedSubviews: [openPicker, status])
        stack.axis = .vertical
        stack.alignment = .center
        stack.spacing = 12
        stack.translatesAutoresizingMaskIntoConstraints = false
        view.addSubview(stack)
        NSLayoutConstraint.activate([
            stack.centerXAnchor.constraint(equalTo: view.centerXAnchor),
            stack.centerYAnchor.constraint(equalTo: view.centerYAnchor),
        ])
    }

    @objc private func presentPicker() {
        var config = PHPickerConfiguration()
        config.filter = .images
        config.selectionLimit = 1
        config.preferredAssetRepresentationMode = .current
        let picker = PHPickerViewController(configuration: config)
        picker.delegate = self
        present(picker, animated: true)
    }

    func picker(_ picker: PHPickerViewController, didFinishPicking results: [PHPickerResult]) {
        picker.dismiss(animated: true)
        if results.isEmpty {
            record("Cancelled", resultCount: 0)
            return
        }
        guard results.count == 1, let provider = results.first?.itemProvider else {
            record("Unexpected results", resultCount: results.count)
            return
        }
        guard let imageType = provider.registeredContentTypes.first(where: { $0.conforms(to: .image) }) else {
            record("Image data unavailable", resultCount: 1)
            return
        }
        provider.loadDataRepresentation(for: imageType) { data, error in
            DispatchQueue.main.async {
                guard error == nil, let data,
                      let source = CGImageSourceCreateWithData(data as CFData, nil),
                      let image = CGImageSourceCreateImageAtIndex(source, 0, nil),
                      let marker = decodeMarker(from: image) else {
                    self.record("Image decoding failed", resultCount: 1)
                    return
                }
                self.selectedMarkers.append(marker)
                self.record("Selected", resultCount: 1)
            }
        }
    }

    private func record(_ action: String, resultCount: Int) {
        let auth = authStatusString(PHPhotoLibrary.authorizationStatus(for: .readWrite))
        events.append(Event(action: action, directLibraryAuth: auth, resultCount: resultCount, selectedMarkers: selectedMarkers))
        do {
            let docs = try FileManager.default.url(for: .documentDirectory, in: .userDomainMask, appropriateFor: nil, create: true)
            try JSONEncoder().encode(events).write(to: docs.appendingPathComponent("picker.json"), options: .atomic)
            status.text = action
        } catch {
            status.text = "Report write failed"
        }
    }
}
