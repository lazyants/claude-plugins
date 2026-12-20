// The app macOS requires around a widget. It has no window.
//
//   --reload       redraw the widget; scripts/widget_refresh.py runs this after each read.
//   no arguments   a click on the widget opened the app: ask for a read, as the button does.

import Foundation
import WidgetKit

@main struct CodeLimitApp {
    static func main() {
        guard CommandLine.arguments.contains("--reload") else {
            let request = NSHomeDirectory() + "/Library/Application Support/code-limit/refresh-request"
            try? Data(String(Date.now.timeIntervalSince1970).utf8).write(to: URL(fileURLWithPath: request))
            return
        }
        WidgetCenter.shared.reloadTimelines(ofKind: "code-limit")
        // The call above only queues a message. An answer to a later one proves it was delivered.
        WidgetCenter.shared.getCurrentConfigurations { _ in exit(0) }
        RunLoop.main.run(until: Date.now.addingTimeInterval(10))
        exit(1)
    }
}
