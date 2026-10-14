// A send's notice where the conversation shows its message (C-29.17).
// Foundation only; part of conftest.CORE_PROBE.
import Foundation

func projectRestoredTimeline(_ timeline: Timeline, state: ConversationStoreState,
                             conversationID: String) -> [String: Any] {
    var out = project(timeline)
    out["turns"] = Dictionary(uniqueKeysWithValues: timeline.order.compactMap { id -> (String, Any)? in
        guard let turn = timeline.turn(id) else { return nil }
        var row = project(turn)
        row["attachments"] = turn.attachments
        row["settings"] = turn.settings.map(jsonObject) as Any? ?? NSNull()
        row["items"] = turn.items.count
        return (id, row)
    })
    out["items"] = timeline.items.map { item -> [String: Any] in
        var row = project(item)
        if case .person = item.content, let id = item.messageID {
            let notice = state.sendNotice(conversationID: conversationID, messageID: id)
            row["notice"] = notice.map(project) as Any? ?? NSNull()
            row["status_text"] = state.statusText(conversationID: conversationID, messageID: id) as Any? ?? NSNull()
            row["notice_under_bubble"] = notice.map { $0.kind != .waiting } ?? false
        }
        return row
    }
    return out
}

/// `send-layout <input.json>` folds sends, focus, receipts and local rows as the
/// app does. Every snapshot includes the timeline's person bubbles, their status
/// words, the composer and sidebar notices, and recoverable failed creates.
func runSendLayout(_ data: Data) throws -> [String: Any] {
    let input = try JSONValue.parse(data)
    let main = input["conversation_id"]?.string ?? "cv"
    let watched = input["conversations"]?.array?.compactMap(\.string) ?? [main]
    let scratch = FileManager.default.temporaryDirectory.appendingPathComponent("sf-send-layout-" + UUID().uuidString)
    try FileManager.default.createDirectory(at: scratch, withIntermediateDirectories: true)
    defer { try? FileManager.default.removeItem(at: scratch) }
    let journalURL = scratch.appendingPathComponent("outbox.json")
    var state = ConversationStoreState()
    var drafts: [FailedConversationDraft] = []
    var snapshots: [[String: Any]] = []
    for step in input["steps"]?.array ?? [] {
        var did: [String: Any] = [:]
        if let conversations = step["upsert"] {
            for conversation in try conversations.decode([Conversation].self) { state.upsert(conversation) }
        }
        if let receipts = step["receipts"] {
            for receipt in try receipts.decode([Receipt].self) { state.apply(receipt: receipt) }
        }
        if let page = step["page"] {
            did["page"] = pageResult(state.apply(events: try page.decode(EventsPage.self),
                                                 conversationID: step["page_conversation"]?.string ?? main))
        }
        if let local = step["local"] {
            state.addLocalMessage(conversationID: local["conversation_id"]?.string ?? main,
                                  messageID: local["message_id"]?.string ?? "", text: local["text"]?.string ?? "",
                                  attachments: local["attachments"]?.array?.compactMap(\.string) ?? [],
                                  settings: try local["settings"].flatMap { $0.isNull ? nil : $0 }
                                      .map { try $0.decode(ConversationSettings.self) })
        }
        if let sends = step["sends"] {
            let entries = try sends.decode([OutboxEntry].self)
            did["differs"] = state.differs(sends: entries)
            state.apply(sends: entries)
            var twice = state
            twice.apply(sends: entries)
            did["idempotent"] = twice == state
            did["differs_after"] = state.differs(sends: entries)
            var journal = OutboxJournal()
            journal.entries = entries
            try sortedEncoder.encode(journal).write(to: journalURL)
            drafts = try Outbox(url: journalURL).failedDrafts
        }
        if let withdrawn = step["withdraw_local"]?.string {
            state.withdrawLocal(conversationID: step["withdraw_conversation"]?.string ?? main, messageID: withdrawn)
        }
        if step["focus"] != nil {
            state.focus(step["focus"]?.string)
            var twice = state
            twice.focus(step["focus"]?.string)
            did["idempotent"] = twice == state
        }
        let sidebar = Dictionary(state.sidebarEntries().compactMap { entry -> (String, Any)? in
            guard case .conversation(let id) = entry.target else { return nil }
            return (id, entry.sendProblem?.rawValue as Any? ?? NSNull())
        }, uniquingKeysWith: { first, _ in first })
        var conversations: [String: Any] = [:]
        for id in watched {
            let timeline = state.timelines[id]
            var messages = Set(state.sends.values.filter { $0.conversation == id && $0.kind == .messageSubmit }.map(\.key))
            messages.formUnion(timeline?.order ?? [])
            let orderedSends = state.sends.values.filter { $0.conversation == id }.sorted { $0.order < $1.order }
            conversations[id] = [
                "stuck": state.stuckSend(in: id).map(project) as Any? ?? NSNull(),
                "stuck_before": Dictionary(uniqueKeysWithValues: orderedSends.map { entry in
                    (entry.key, state.stuckSend(in: id, before: entry.order).map(project) as Any? ?? NSNull())
                }),
                "send_problem": state.sendProblem(in: id)?.rawValue as Any? ?? NSNull(),
                "sidebar": sidebar[id] ?? NSNull(),
                "held": state.conversation(id)?.blocked_by != nil,
                "timeline": timeline.map { projectRestoredTimeline($0, state: state, conversationID: id) }
                    as Any? ?? NSNull(),
                "notices": Dictionary(uniqueKeysWithValues: messages.map { messageID in
                    (messageID, state.sendNotice(conversationID: id, messageID: messageID).map(project) as Any? ?? NSNull())
                }),
            ]
        }
        snapshots.append([
            "did": did, "focused": state.focusedConversationID as Any? ?? NSNull(), "conversations": conversations,
            "create_notices": state.createNotices.map(project), "send_notices": state.sendNotices.mapValues(project),
            "sends": state.sends.keys.sorted(),
            "failed_drafts": drafts.map { draft -> [String: Any] in
                ["id": draft.id, "text": draft.text, "messages": draft.messages.map(\.key),
                 "failure": project(draft.failure), "detail": draft.failure.detail,
                 "fix": draft.failure.fix as Any? ?? NSNull()]
            },
        ])
    }
    return ["snapshots": snapshots]
}
