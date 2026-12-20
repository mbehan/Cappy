import XCTest
import UIKit
import ImageIO
import UniformTypeIdentifiers

final class ScreenshotTests: XCTestCase {
    struct Recipe: Decodable {
        let bundleIdentifier: String
        let fixture: String?
        let appEnvironmentPrefix: String?
        let launchArguments: [String]?
        let language: String
        let locale: String
        let captureSize: [Int]
        let captureDirectory: String?
        let shots: [Shot]
    }
    struct Shot: Decodable {
        let name: String
        let screen: String?
        let orientation: String?
        let inputs: [String: String]?
        let steps: [Step]
    }
    struct Step: Decodable {
        let action: String
        let target: String?
        let kind: String?
        let text: String?
        let direction: String?
        let count: Int?
        let seconds: Double?
    }

    @MainActor
    func testCaptureRecipe() throws {
        continueAfterFailure = false
        guard let path = ProcessInfo.processInfo.environment["SCREENSHOT_RECIPE"] else {
            throw XCTSkip("Run screenshot-workflow/capture-screenshots.py to supply a capture recipe.")
        }
        let recipe = try JSONDecoder().decode(Recipe.self, from: Data(contentsOf: URL(fileURLWithPath: path)))
        let app = XCUIApplication(bundleIdentifier: recipe.bundleIdentifier)
        let prefix = recipe.appEnvironmentPrefix ?? "SCREENSHOT"
        defer { app.terminate() }
        for shot in recipe.shots {
            app.terminate()
            XCUIDevice.shared.orientation = shot.orientation == "landscape" ? .landscapeLeft : .portrait
            var environment = ["TZ": "UTC"]
            environment["\(prefix)_FIXTURE"] = recipe.fixture
            environment["\(prefix)_SCREEN"] = shot.screen
            if let inputs = shot.inputs {
                environment["\(prefix)_INPUTS"] = String(decoding: try JSONEncoder().encode(inputs), as: UTF8.self)
            }
            app.launchEnvironment = environment
            app.launchArguments = ["-AppleLanguages", "(\(recipe.language))", "-AppleLocale", recipe.locale,
                                   "-UIPreferredContentSizeCategoryName", "UICTContentSizeCategoryL"]
                + (recipe.launchArguments ?? [])
            app.launch()
            XCTAssertTrue(app.wait(for: .runningForeground, timeout: 20))
            for step in shot.steps {
                try perform(step, in: app)
            }
            dismissKeyboardIntroduction(in: app)
            XCTAssertEqual(app.alerts.count, 0, "An alert would obscure the capture")
            // Let keyboard dismissal and scrolling animations finish after the final assertion.
            Thread.sleep(forTimeInterval: 0.5)
            var captureImage: UIImage
            if let directory = recipe.captureDirectory {
                // The host captures Duo's explicit panel while this test holds the UI still.
                let root = URL(fileURLWithPath: directory)
                let response = root.appendingPathComponent("\(shot.name).png")
                try Data().write(to: root.appendingPathComponent("\(shot.name).request"), options: .atomic)
                let deadline = Date().addingTimeInterval(30)
                while !FileManager.default.fileExists(atPath: response.path), Date() < deadline {
                    Thread.sleep(forTimeInterval: 0.1)
                }
                captureImage = try XCTUnwrap(UIImage(data: Data(contentsOf: response)), "No host display capture")
            } else {
                let screenshots = XCUIScreen.screens.map { $0.screenshot() }
                let screenshot = try XCTUnwrap(screenshots.first { capture in
                    guard let image = capture.image.cgImage else { return false }
                    return [image.width, image.height].sorted() == recipe.captureSize.sorted()
                }, "No active display matches the recipe's native capture size")
                captureImage = screenshot.image
            }
            // XCUI screenshots can encode landscape as UIImage orientation over portrait pixels.
            // Bake that orientation into the pixels before encoding a metadata-free PNG.
            if captureImage.imageOrientation != .up, let raw = captureImage.cgImage {
                let swapsAxes: Bool
                switch captureImage.imageOrientation {
                case .left, .right, .leftMirrored, .rightMirrored: swapsAxes = true
                default: swapsAxes = false
                }
                let size = CGSize(width: swapsAxes ? raw.height : raw.width,
                                  height: swapsAxes ? raw.width : raw.height)
                let format = UIGraphicsImageRendererFormat()
                format.scale = 1
                format.opaque = true
                format.preferredRange = .standard
                let original = captureImage
                captureImage = UIGraphicsImageRenderer(size: size, format: format).image { _ in
                    original.draw(in: CGRect(origin: .zero, size: size))
                }
            }
            // App Store Connect rejects alpha channels. Render opaque at the original pixel size.
            guard let source = captureImage.cgImage,
                  let colorSpace = CGColorSpace(name: CGColorSpace.sRGB),
                  let context = CGContext(
                    data: nil, width: source.width, height: source.height,
                    bitsPerComponent: 8, bytesPerRow: source.width * 4, space: colorSpace,
                    bitmapInfo: CGImageAlphaInfo.noneSkipLast.rawValue
                  ) else { throw CaptureError("Could not create an opaque image context") }
            let expectedSize = shot.orientation == "landscape" ? recipe.captureSize.reversed().map { $0 } : recipe.captureSize
            XCTAssertEqual([source.width, source.height], expectedSize, "Unexpected capture orientation or display")
            context.draw(source, in: CGRect(x: 0, y: 0, width: source.width, height: source.height))
            if let pixels = context.data?.assumingMemoryBound(to: UInt8.self) {
                XCTAssertTrue(stride(from: 0, to: context.bytesPerRow * source.height, by: 1024).contains {
                    pixels[$0] > 0 || pixels[$0 + 1] > 0 || pixels[$0 + 2] > 0
                }, "The selected display produced a blank capture")
            }
            guard let opaque = context.makeImage() else { throw CaptureError("Could not render capture") }
            let data = NSMutableData()
            guard let destination = CGImageDestinationCreateWithData(data, UTType.png.identifier as CFString, 1, nil) else {
                throw CaptureError("Could not create PNG encoder")
            }
            CGImageDestinationAddImage(destination, opaque, nil)
            guard CGImageDestinationFinalize(destination) else { throw CaptureError("Could not encode capture") }
            let attachment = XCTAttachment(data: data as Data, uniformTypeIdentifier: "public.png")
            attachment.name = "capture-\(shot.name)"
            attachment.lifetime = .keepAlways
            add(attachment)
            let hierarchy = XCTAttachment(string: app.debugDescription)
            hierarchy.name = "ui-\(shot.name)"
            hierarchy.lifetime = .keepAlways
            add(hierarchy)
        }
    }

    @MainActor
    private func element(_ step: Step, in app: XCUIApplication) throws -> XCUIElement {
        guard let target = step.target else { throw CaptureError("Action requires target") }
        let query: XCUIElementQuery
        switch step.kind {
        case "button": query = app.buttons
        case "textField": query = app.textFields
        case "textView": query = app.textViews
        case "text": query = app.staticTexts
        case "scrollView": query = app.scrollViews
        default: query = app.descendants(matching: .any)
        }
        return query.matching(NSPredicate(format: "identifier == %@ OR label == %@", target, target)).firstMatch
    }

    @MainActor
    private func perform(_ step: Step, in app: XCUIApplication) throws {
        switch step.action {
        case "wait":
            let target = try element(step, in: app)
            XCTAssertTrue(target.waitForExistence(timeout: step.seconds ?? 15), "Missing \(step.target ?? "")")
        case "assertValue":
            let target = try element(step, in: app)
            XCTAssertTrue(target.waitForExistence(timeout: 15))
            XCTAssertEqual(target.value as? String, step.text, "Unexpected input value")
        case "tap", "type":
            let target = try element(step, in: app)
            XCTAssertTrue(target.waitForExistence(timeout: 15), "Missing \(step.target ?? "")")
            XCTAssertTrue(target.isHittable, "Not visible: \(step.target ?? "")")
            target.tap()
            dismissKeyboardIntroduction(in: app)
            if step.action == "type" { target.typeText(step.text ?? "") }
        case "scrollTo":
            let target = try element(step, in: app)
            for _ in 0..<(step.count ?? 12) {
                if visible(target, in: app) { break }
                swipe(step.direction ?? "up", in: app)
            }
            XCTAssertTrue(visible(target, in: app), "Could not scroll to \(step.target ?? "")")
        case "swipe":
            for _ in 0..<(step.count ?? 1) { swipe(step.direction ?? "up", in: app) }
        case "pause":
            Thread.sleep(forTimeInterval: min(step.seconds ?? 1, 10))
        default: throw CaptureError("Unknown action: \(step.action)")
        }
    }

    @MainActor
    private func dismissKeyboardIntroduction(in app: XCUIApplication) {
        // Fresh simulators can present this system tutorial over the first text editor.
        let introduction = app.staticTexts.matching(
            NSPredicate(format: "label BEGINSWITH %@", "Speed up your typing by sliding")
        ).firstMatch
        if introduction.waitForExistence(timeout: 1) {
            app.buttons["Continue"].tap()
        }
    }

    @MainActor
    private func visible(_ element: XCUIElement, in app: XCUIApplication) -> Bool {
        guard element.exists, element.isHittable else { return false }
        let window = app.windows.firstMatch.frame
        let frame = element.frame
        var top = window.minY
        var bottom = window.maxY
        // Use the actual chrome, which differs by device and orientation.
        // A fixed inset can reject a fully visible row at the end of a scroll view.
        func overlapsColumn(_ other: CGRect) -> Bool {
            other.maxX > frame.minX && other.minX < frame.maxX
        }
        for bar in app.navigationBars.allElementsBoundByIndex where bar.isHittable {
            if overlapsColumn(bar.frame) { top = max(top, bar.frame.maxY) }
        }
        for obstruction in app.tabBars.allElementsBoundByIndex + app.keyboards.allElementsBoundByIndex
            where obstruction.isHittable {
            if overlapsColumn(obstruction.frame) { bottom = min(bottom, obstruction.frame.minY) }
        }
        let visibleArea = CGRect(x: window.minX, y: top, width: window.width, height: max(0, bottom - top))
        // Accessibility frames may differ by a fraction of a point at their edges.
        return visibleArea.insetBy(dx: -1, dy: -1).contains(frame)
    }

    @MainActor
    private func swipe(_ direction: String, in app: XCUIApplication) {
        // Wide layouts expose the narrow sidebar first. Scroll the main content area.
        let container = app.scrollViews.allElementsBoundByIndex.filter { $0.isHittable }.max {
            $0.frame.width * $0.frame.height < $1.frame.width * $1.frame.height
        } ?? app
        switch direction {
        case "down": container.swipeDown()
        case "left": container.swipeLeft()
        case "right": container.swipeRight()
        default: container.swipeUp()
        }
    }
}

private struct CaptureError: Error, CustomStringConvertible {
    let description: String
    init(_ description: String) { self.description = description }
}
