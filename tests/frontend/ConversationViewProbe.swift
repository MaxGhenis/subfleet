// Host the conversation window's real views without opening a window or running
// the app: the pinned strip with and without waiting cards, and a sidebar row
// with and without its hand badge (C-27.5). SwiftUI builds no accessibility tree
// without an assistive client, so a control is seen by the room it takes, and
// each AppKit-backed one (link and borderless buttons; bordered ones too before
// macOS 26) is clicked and named by the action it fired.
import AppKit
import SwiftUI

@MainActor final class Presses {
    var review = 0, stop = 0, badge = 0
    var recovery: [String] = []
}

@MainActor func host<V: View>(_ view: V, width: CGFloat) -> (size: CGSize, buttons: [NSButton], window: NSWindow) {
    let hosting = NSHostingView(rootView: view)
    let size = hosting.fittingSize
    hosting.frame = NSRect(x: 0, y: 0, width: width, height: max(size.height, 24))
    // Never ordered front: a layout test must not show a window.
    let window = NSWindow(contentRect: hosting.frame, styleMask: [.borderless], backing: .buffered, defer: false)
    window.contentView = hosting
    hosting.layoutSubtreeIfNeeded()
    func all(_ view: NSView) -> [NSView] { [view] + view.subviews.flatMap(all) }
    return (size, all(hosting).compactMap { $0 as? NSButton }, window)
}

@MainActor func renderedWords(_ view: NSView, to url: URL) async throws -> String {
    view.layoutSubtreeIfNeeded()
    if let warm = view.bitmapImageRepForCachingDisplay(in: view.bounds) { view.cacheDisplay(in: view.bounds, to: warm) }
    try await Task.sleep(nanoseconds: 700_000_000)
    view.layoutSubtreeIfNeeded()
    let size = view.bounds.size
    let rep = NSBitmapImageRep(bitmapDataPlanes: nil, pixelsWide: Int(size.width * 2), pixelsHigh: Int(size.height * 2),
        bitsPerSample: 8, samplesPerPixel: 4, hasAlpha: true, isPlanar: false, colorSpaceName: .deviceRGB,
        bytesPerRow: 0, bitsPerPixel: 0)!
    rep.size = size
    view.cacheDisplay(in: view.bounds, to: rep)
    try rep.representation(using: .png, properties: [:])!.write(to: url)
    let process = Process()
    process.executableURL = URL(fileURLWithPath: ProcessInfo.processInfo.environment["CONVERSATION_TESSERACT"]!)
    process.arguments = [url.path, "stdout", "--psm", "6"]
    let output = Pipe()
    process.standardOutput = output
    process.standardError = FileHandle.nullDevice
    try process.run()
    let data = output.fileHandleForReading.readDataToEndOfFile()
    process.waitUntilExit()
    return String(data: data, encoding: .utf8) ?? ""
}

@main
struct ConversationViewProbe {
    @MainActor static func main() async throws {
        NSApplication.shared.setActivationPolicy(.prohibited)
        var windows: [NSWindow] = []
        var strips: [[String: Any]] = []
        for (pending, stops) in [(0, true), (1, true), (2, true), (12, true), (1, false)] {
            let presses = Presses()
            // One state for all, so only the Review button changes the room the strip takes.
            let turn = TurnTimeline(messageID: "m7", state: "approval-needed")
            let strip = LiveTurnStrip(turn: turn, pendingApprovals: pending,
                                      review: { presses.review += 1 }, stop: stops ? { presses.stop += 1 } : nil)
            let hosted = host(strip, width: 640)
            windows.append(hosted.window)
            // Which AppKit button does what: macOS 15 backs a bordered button with
            // one, macOS 26 draws it in SwiftUI, so Review is clicked only on the first.
            let clicks = hosted.buttons.map { button -> String in
                let before = (presses.review, presses.stop)
                button.performClick(nil)
                return presses.review > before.0 ? "review" : presses.stop > before.1 ? "stop" : "none"
            }
            strips.append(["pending": pending, "stops": stops, "width": hosted.size.width, "height": hosted.size.height,
                           "clicks": clicks, "label": reviewButtonLabel(pending: pending) as Any? ?? NSNull()])
        }
        var rows: [[String: Any]] = []
        for pending in [0, 2] {
            let presses = Presses()
            let entry = SidebarEntry(id: "cv:cv-1", target: .conversation("cv-1"), provider: "claude",
                                     title: "Subfleet desktop transition", subtitle: "~/subfleet-v2", workspace: nil,
                                     date: nil, pendingApprovals: pending, active: true, blockedBy: nil,
                                     liveElsewhere: false, continuable: true, continueBlocker: nil)
            let hosted = host(SidebarRow(entry: entry, showApprovals: { presses.badge += 1 }), width: 300)
            windows.append(hosted.window)
            let clicks = hosted.buttons.map { button -> String in
                let before = presses.badge
                button.performClick(nil)
                return presses.badge > before ? "badge" : "none"
            }
            rows.append(["pending": pending, "width": hosted.size.width, "clicks": clicks,
                         "spoken": approvalsWaitingWords(pending)])
        }
        var blockers: [[String: Any]] = []
        for reason in ["unfinished-turn", "delivery-unknown"] {
            let conversation = Conversation(
                conversation_id: "blocked", provider: "claude", workspace: "/tmp/project", workspace_kind: "in-place",
                allow_main: false, settings: ConversationSettings(model: "claude-opus-5-5"), origin: "person",
                blocked_by: reason, created_at: "2026-09-24T12:00:00Z", updated_at: "2026-10-03T12:45:00Z",
                last_message: LastMessage(message_id: "uncertain", state: "delivery-unknown"),
                pending_approvals: 0, active: false)
            let banner = makeBlockedBanner(for: conversation, timeline: nil)!
            let presses = Presses()
            let hosted = host(BlockedConversationBanner(banner: banner) { choice in
                switch choice.action {
                case .unblock(let choice): presses.recovery.append(choice.rawValue)
                case .resolve(_, let resolution): presses.recovery.append(resolution.rawValue)
                }
            }, width: 640)
            windows.append(hosted.window)
            for button in hosted.buttons { button.performClick(nil) }
            var state = ConversationStoreState()
            state.upsert(conversation)
            let entry = state.sidebarEntries()[0]
            let marked = host(SidebarRow(entry: entry, showApprovals: {}), width: 300)
            windows.append(marked.window)
            var plain = entry
            plain.blockedBy = nil
            let unmarked = host(SidebarRow(entry: plain, showApprovals: {}), width: 300)
            windows.append(unmarked.window)
            blockers.append(["reason": reason, "labels": banner.choices.map(\.label), "clicks": presses.recovery,
                             "needs_you": entry.needsYouLabel as Any? ?? NSNull(),
                             "marked_width": marked.size.width, "plain_width": unmarked.size.width])
        }
        let notice = TaskNotification(summary: "Background tests completed", status: "completed", exitCode: 0)
        let notification = host(TaskNotificationView(notice: notice), width: 640)
        windows.append(notification.window)
        var sendNotices: [[String: Any]] = []
        for (kind, actions) in [(SendNotice.Kind.retrying, [SendNotice.Action.sendNow, .withdraw]),
                                (.needsPerson, [.tryAgain, .withdraw]), (.refused, [.tryAgain, .withdraw])] {
            let shown = SendNotice(key: "unsent", kind: kind, status: "Not sent", detail: "The image could not be copied",
                                   reason: "copy-blocked", fix: "Move the directory, then send again", then: nil,
                                   failures: 2, actions: actions)
            let presses = Presses()
            let hosted = host(SendNoticeView(notice: shown) { presses.recovery.append($0.rawValue) }
                .environment(\.colorScheme, .light).background(Theme.surface.conversation.color), width: 640)
            windows.append(hosted.window)
            // SwiftUI draws the labels over the AppKit buttons. Read the actual
            // drawing; without an assistive client the buttons have no AX names.
            let drawing = hosted.window.contentView!
            let png = URL(fileURLWithPath: CommandLine.arguments[1]).appendingPathComponent(kind.rawValue + ".png")
            let renderedText = try await renderedWords(drawing, to: png)
            for button in hosted.buttons { button.performClick(nil) }
            sendNotices.append(["kind": kind.rawValue, "clicks": presses.recovery, "rendered_text": renderedText])
        }
        let settings = ConversationSettings(model: "opus[1m]")
        let create = ConversationCreateArgs(request_id: "refused", provider: "claude", workspace: "/tmp/project",
                                            settings: settings)
        let failure = OutboxFailure(code: 1, reason: "copy-blocked", message: "copy-blocked: the image could not be copied",
                                    retryable: false, fix: "Move the directory, then send again", consecutive: 1)
        let failedDraft = FailedConversationDraft(id: "refused", create: create, failure: failure,
                                                 messages: [], createdAt: "2026-10-14T12:00:00Z")
        let withFix = host(FailedConversationDraftView(draft: failedDraft, changeFolder: {}, copy: {}, discard: {})
            .frame(width: 640), width: 640)
        windows.append(withFix.window)
        var withoutFix = failedDraft
        withoutFix.failure.fix = nil
        let plainDraft = host(FailedConversationDraftView(draft: withoutFix, changeFolder: {}, copy: {}, discard: {})
            .frame(width: 640), width: 640)
        windows.append(plainDraft.window)
        let result: [String: Any] = ["strips": strips, "rows": rows, "blockers": blockers,
                                     "send_notices": sendNotices,
                                     "failed_draft": ["with_fix_height": withFix.size.height,
                                                       "without_fix_height": plainDraft.size.height],
                                     "task_notice": ["height": notification.size.height,
                                                      "detail": notice.detail, "buttons": notification.buttons.count],
                                     "visible_windows": NSApp.windows.filter(\.isVisible).count]
        print(String(data: try JSONSerialization.data(withJSONObject: result, options: [.sortedKeys]), encoding: .utf8)!)
        withExtendedLifetime(windows) {}
    }
}
