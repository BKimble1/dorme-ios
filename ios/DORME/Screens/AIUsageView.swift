import SwiftUI
import DORMEKit

/// Settings > AI usage (2026-12-01): what Dorm-e's cloud AI used today, per provider, with the source of every figure.
/// "Provider" = reported by Groq / Gemini / OpenRouter (response usage fields, rate-limit headers, key API);
/// "Robot" = counted or measured on Dorm-e; "Estimated" = worked out on Dorm-e; "Docs" = from the provider's
/// documentation. Read-only: the robot never sends API keys to the app.
struct AIUsageView: View {
    @Environment(RobotStore.self) private var store
    @State private var report: AIUsageReport?
    @State private var loading = false
    @State private var failed = false

    var body: some View {
        Form {
            if store.isDemo {
                Section { Text("AI usage is shown when the app is connected to the real DORM-E.").foregroundStyle(.secondary) }
            } else if let r = report {
                todaySection(r)
                policySection(r)
                ForEach(r.providers ?? []) { p in providerSection(p) }
                historySection(r)
                legendSection(r)
            } else if failed {
                Section {
                    Text("DORM-E's AI service did not answer. It may be off, or the robot may be offline.")
                        .foregroundStyle(.secondary)
                    Button("Try again") { Task { await load(refresh: true) } }
                }
            } else {
                Section { HStack { ProgressView(); Text("Reading usage from DORM-E").foregroundStyle(.secondary) } }
            }
        }
        .navigationTitle("AI usage")
        .toolbar {
            ToolbarItem(placement: .primaryAction) {
                Button { Task { await load(refresh: true) } } label: { Image(systemName: "arrow.clockwise") }
                    .disabled(loading || store.isDemo)
                    .accessibilityLabel("Refresh")
            }
        }
        .refreshable { await load(refresh: true) }
        .task {
            guard !store.isDemo else { return }
            await load(refresh: true)
            while !Task.isCancelled {
                try? await Task.sleep(nanoseconds: 30_000_000_000)
                if Task.isCancelled { break }
                await load(refresh: false)
            }
        }
    }

    private func load(refresh: Bool) async {
        loading = true
        defer { loading = false }
        if let r = await store.aiUsage(refresh: refresh) {
            report = r
            failed = false
        } else if report == nil {
            failed = true
        }
    }

    // MARK: Sections

    @ViewBuilder private func todaySection(_ r: AIUsageReport) -> some View {
        let t = r.today
        Section {
            UsageRow("Questions answered", value: "\(t?.turns ?? 0)", source: "robot",
                     detail: (t?.visionTurns ?? 0) > 0 ? "\(t?.visionTurns ?? 0) used the camera" : nil)
            UsageRow("Cloud requests", value: "\(t?.requests ?? 0)", source: "robot",
                     detail: requestDetail(t))
            UsageRow("Tokens reported", value: Fmt.count(t?.tokensReportedByProvider), source: "provider",
                     detail: "In \(Fmt.count(t?.tokensIn)) · out \(Fmt.count(t?.tokensOut)) (all sources)")
            if (t?.tokensEstimated ?? 0) > 0 {
                UsageRow("Tokens estimated", value: Fmt.count(t?.tokensEstimated), source: "estimated",
                         detail: "A provider sent no usage; counted as characters ÷ 4")
            }
            UsageRow("Speech-to-text", value: "\(t?.transcriptions ?? 0)", source: "robot",
                     detail: "\(Fmt.minutes(t?.audioS)) of audio sent")
            UsageRow("Camera requests", value: "\(t?.cameraRequests ?? 0)", source: "robot",
                     detail: "\(t?.images ?? 0) pictures sent" + capText(r.uploads?.imagesCap))
            UsageRow("Answer time", value: Fmt.ms(t?.turnLatencyMs?.avg), source: "robot",
                     detail: t?.turnLatencyMs?.p90 != nil ? "90 % within \(Fmt.ms(t?.turnLatencyMs?.p90)) · after you stop talking, until the reply is ready" : nil)
            UsageRow("Spending", value: Fmt.usd(totalSpend(r)), source: spendSource(r),
                     detail: "Free tiers only")
        } header: {
            Text("Today")
        } footer: {
            if let g = r.generatedAt {
                Text("Updated \(Date(timeIntervalSince1970: g).formatted(date: .omitted, time: .shortened)). Day \(r.today?.day ?? "").")
            }
        }
    }

    @ViewBuilder private func policySection(_ r: AIUsageReport) -> some View {
        Section {
            HStack {
                Label("Free-only policy", systemImage: "lock.shield")
                Spacer()
                Text(r.policy?.freeOnly == true ? "Enforced" : "Unknown")
                    .foregroundStyle(r.policy?.freeOnly == true ? Theme.good : Theme.warn)
            }
            if r.policy?.paidUsageDetected == true {
                Label("Credit use was detected on a key. That provider is blocked until you check its account.",
                      systemImage: "exclamationmark.triangle.fill")
                    .foregroundStyle(Theme.bad)
            }
            ForEach(Array((r.policy?.rules ?? []).enumerated()), id: \.offset) { _, rule in
                Text(rule).font(.footnote).foregroundStyle(.secondary)
            }
        } header: {
            Text("Cost")
        }
    }

    @ViewBuilder private func providerSection(_ p: AIUsageReport.Provider) -> some View {
        Section {
            HStack {
                Circle().fill(statusColor(p.status)).frame(width: 10, height: 10).accessibilityHidden(true)
                Text(statusText(p.status))
                Spacer()
                Text(p.keyPresent == true ? "Key on robot" : "No key").font(.caption).foregroundStyle(.secondary)
            }
            if let d = p.statusDetail { Text(d).font(.footnote).foregroundStyle(.secondary) }
            ForEach(p.cooldowns ?? []) { c in
                UsageRow("On hold: \(short(c.model))", value: Fmt.until(c.until), source: "provider", detail: c.why)
            }
            UsageRow("Requests today", value: "\(p.today?.requests ?? 0)" + capText(p.dailyCap), source: "robot",
                     detail: requestDetail(p.today))
            UsageRow("Tokens today", value: Fmt.count((p.today?.tokensIn ?? 0) + (p.today?.tokensOut ?? 0)),
                     source: (p.today?.tokensEstimated ?? 0) > 0 ? "estimated" : "provider",
                     detail: "In \(Fmt.count(p.today?.tokensIn)) · out \(Fmt.count(p.today?.tokensOut))")
            if (p.today?.transcriptions ?? 0) > 0 {
                UsageRow("Speech-to-text", value: "\(p.today?.transcriptions ?? 0)", source: "robot",
                         detail: Fmt.minutes(p.today?.audioS) + " of audio")
            }
            if (p.today?.cameraRequests ?? 0) > 0 {
                UsageRow("Camera requests", value: "\(p.today?.cameraRequests ?? 0)", source: "robot",
                         detail: "\(p.today?.images ?? 0) pictures")
            }
            UsageRow("Response time", value: Fmt.ms(p.today?.latencyMs?.avg), source: "robot",
                     detail: p.today?.latencyMs?.p90 != nil ? "90 % within \(Fmt.ms(p.today?.latencyMs?.p90))" : nil)
            ForEach(p.quota ?? []) { q in
                UsageRow(short(q.model), value: quotaText(q), source: q.source ?? "provider", detail: quotaDetail(q))
            }
            if let reset = p.reset {
                UsageRow("Quota reset", value: reset.at != nil ? Fmt.until(reset.at) : "—",
                         source: reset.source ?? "documented", detail: reset.text)
            }
            if let s = p.spend {
                UsageRow("Spending", value: Fmt.usd(s.usd), source: s.source ?? "estimated", detail: s.note)
            }
            if let e = p.lastError, let at = e.at {
                UsageRow("Last problem", value: e.kind ?? "error", source: "robot",
                         detail: Date(timeIntervalSince1970: at).formatted(date: .abbreviated, time: .shortened))
            }
            if let models = p.models, !models.isEmpty {
                DisclosureGroup("Models today") {
                    ForEach(models.keys.sorted(), id: \.self) { m in
                        let t = models[m]
                        UsageRow(short(m), value: "\(t?.requests ?? 0)", source: "robot",
                                 detail: "ok \(t?.ok ?? 0) · tokens \(Fmt.count((t?.tokensIn ?? 0) + (t?.tokensOut ?? 0))) · \(Fmt.ms(t?.latencyMs?.avg))")
                    }
                }
            }
        } header: {
            Text(p.label ?? p.name)
        } footer: {
            VStack(alignment: .leading, spacing: 4) {
                ForEach(Array((p.notes ?? []).enumerated()), id: \.offset) { _, n in Text(n) }
            }
        }
    }

    @ViewBuilder private func historySection(_ r: AIUsageReport) -> some View {
        let days = r.history ?? []
        let peak = max(1, days.map(\.total).max() ?? 1)
        Section {
            ForEach(days) { d in
                HStack(spacing: 10) {
                    Text(Fmt.weekday(d.day)).font(.caption.monospacedDigit()).frame(width: 34, alignment: .leading)
                    GeometryReader { geo in
                        Capsule().fill(Theme.accent.opacity(0.75))
                            .frame(width: max(2, geo.size.width * CGFloat(d.total) / CGFloat(peak)))
                    }
                    .frame(height: 8)
                    Text("\(d.total)").font(.caption.monospacedDigit()).frame(width: 36, alignment: .trailing)
                }
                .accessibilityElement(children: .ignore)
                .accessibilityLabel("\(d.day): \(d.total) cloud requests")
            }
        } header: {
            Text("Last 7 days")
        } footer: {
            Text("Cloud requests per day, counted on DORM-E.")
        }
    }

    @ViewBuilder private func legendSection(_ r: AIUsageReport) -> some View {
        Section {
            HStack { SourceTag(source: "provider"); Text("Reported by the provider").font(.footnote) }
            HStack { SourceTag(source: "robot"); Text("Counted or measured on DORM-E").font(.footnote) }
            HStack { SourceTag(source: "estimated"); Text("Estimated on DORM-E").font(.footnote) }
            HStack { SourceTag(source: "documented"); Text("From the provider's documentation").font(.footnote) }
        } header: {
            Text("Where the numbers come from")
        } footer: {
            Text("API keys stay on the robot and are never sent to this app. To change them, run sudo dorme-ai-keys on DORM-E.")
        }
    }

    // MARK: Helpers

    private func requestDetail(_ t: AIUsageReport.Totals?) -> String? {
        guard let t else { return nil }
        var parts: [String] = []
        if let ok = t.ok { parts.append("\(ok) answered") }
        if let e = t.errors, e > 0 { parts.append("\(e) failed") }
        if let r = t.rateLimited, r > 0 { parts.append("\(r) rate-limited") }
        if let l = t.refusedLocally, l > 0 { parts.append("\(l) held back by DORM-E") }
        return parts.isEmpty ? nil : parts.joined(separator: " · ")
    }

    private func capText(_ cap: Int?) -> String { cap.map { " of \($0)" } ?? "" }

    private func quotaText(_ q: AIUsageReport.Quota) -> String {
        if let rem = q.remainingRequests, let lim = q.limitRequests { return "\(rem) of \(lim) left" }
        if let rem = q.remainingRequests { return "\(rem) left" }
        return "—"
    }

    private func quotaDetail(_ q: AIUsageReport.Quota) -> String? {
        var parts: [String] = []
        if let t = q.remainingTokens, let lim = q.limitTokens { parts.append("tokens \(Fmt.count(t)) of \(Fmt.count(lim)) this minute") }
        if let r = q.resetRequestsAt { parts.append("requests reset \(Fmt.until(r))") }
        if let at = q.at { parts.append("as of \(Date(timeIntervalSince1970: at).formatted(date: .omitted, time: .shortened))") }
        return parts.isEmpty ? nil : parts.joined(separator: " · ")
    }

    private func totalSpend(_ r: AIUsageReport) -> Double {
        (r.providers ?? []).reduce(0) { $0 + ($1.spend?.usd ?? 0) }
    }

    private func spendSource(_ r: AIUsageReport) -> String {
        (r.providers ?? []).contains { $0.spend?.source == "provider" } ? "provider" : "estimated"
    }

    private func statusText(_ s: String?) -> String {
        switch s {
        case "available": return "Available"
        case "limited": return "Some models on hold"
        case "cooling_down": return "On hold until its quota resets"
        case "errors": return "Recent errors"
        case "blocked": return "Blocked (free-only policy)"
        case "no_key": return "No key"
        default: return s ?? "Unknown"
        }
    }

    private func statusColor(_ s: String?) -> Color {
        switch s {
        case "available": return Theme.good
        case "limited", "cooling_down", "errors": return Theme.warn
        case "blocked": return Theme.bad
        default: return Theme.inkTertiary
        }
    }

    private func short(_ model: String?) -> String {
        guard let m = model else { return "?" }
        return m.split(separator: "/").last.map(String.init) ?? m
    }
}

/// One figure with its source tag.
struct UsageRow: View {
    var title: String
    var value: String
    var source: String
    var detail: String?

    init(_ title: String, value: String, source: String, detail: String? = nil) {
        self.title = title
        self.value = value
        self.source = source
        self.detail = detail
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 3) {
            HStack(alignment: .firstTextBaseline) {
                Text(title)
                Spacer(minLength: 8)
                Text(value).monospacedDigit().foregroundStyle(.secondary)
                SourceTag(source: source)
            }
            if let detail { Text(detail).font(.caption).foregroundStyle(.secondary) }
        }
        .accessibilityElement(children: .combine)
    }
}

/// Small capsule that says where a number came from.
struct SourceTag: View {
    var source: String

    var body: some View {
        Text(label)
            .font(.caption2.weight(.semibold))
            .padding(.horizontal, 6)
            .padding(.vertical, 2)
            .foregroundStyle(color)
            .background(color.opacity(0.12), in: Capsule())
            .accessibilityLabel("Source: \(label)")
    }

    private var label: String {
        switch source {
        case "provider": return "Provider"
        case "robot": return "Robot"
        case "estimated": return "Estimated"
        case "documented": return "Docs"
        default: return source.capitalized
        }
    }

    private var color: Color {
        switch source {
        case "provider": return Theme.good
        case "robot": return Theme.inkSecondary
        case "estimated": return Theme.warn
        default: return Theme.accent
        }
    }
}

/// Number formatting for the usage screen.
enum Fmt {
    static func count(_ n: Int?) -> String {
        guard let n else { return "0" }
        if n >= 1_000_000 { return String(format: "%.1fM", Double(n) / 1_000_000) }
        if n >= 10_000 { return String(format: "%.0fk", Double(n) / 1_000) }
        if n >= 1_000 { return String(format: "%.1fk", Double(n) / 1_000) }
        return "\(n)"
    }

    static func ms(_ v: Int?) -> String {
        guard let v else { return "—" }
        return v >= 1000 ? String(format: "%.1f s", Double(v) / 1000) : "\(v) ms"
    }

    static func minutes(_ s: Double?) -> String {
        let s = s ?? 0
        return s < 60 ? String(format: "%.0f s", s) : String(format: "%.1f min", s / 60)
    }

    static func usd(_ v: Double?) -> String { String(format: "$%.2f", v ?? 0) }

    static func until(_ t: Double?) -> String {
        guard let t else { return "—" }
        let d = Date(timeIntervalSince1970: t)
        let mins = Int(d.timeIntervalSinceNow / 60)
        if mins <= 0 { return "now" }
        if mins < 60 { return "in \(mins) min" }
        if mins < 24 * 60 { return "in \(mins / 60) h \(mins % 60) min" }
        return d.formatted(date: .abbreviated, time: .shortened)
    }

    static func weekday(_ day: String) -> String {
        let f = DateFormatter()
        f.dateFormat = "yyyy-MM-dd"
        guard let d = f.date(from: day) else { return day }
        let w = DateFormatter()
        w.dateFormat = "EEE"
        return w.string(from: d)
    }
}
