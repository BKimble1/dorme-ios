import SwiftUI
import DORMEKit

/// Everything that is not driving: where the robot is, its Wi-Fi, remote access, pairing, restarts, demo.
struct SettingsView: View {
    @Environment(RobotStore.self) private var store
    @Environment(\.dismiss) private var dismiss
    @Environment(\.openURL) private var openURL
    @State private var showBluetooth = false
    @State private var confirm: String?
    @State private var note: String?

    var body: some View {
        NavigationStack {
            Form {
                Section("Robot") {
                    LabeledContent("Address", value: store.network?.displayName ?? (store.isDemo ? "Demo" : "Not connected"))
                    if let s = store.state, !store.isDemo {
                        LabeledContent("Software", value: s.robot.software)
                        if let fw = s.connection.firmware { LabeledContent("Controller", value: fw) }
                    }
                    if store.hasClient {
                        Button("Disconnect", role: .destructive) { store.disconnect() }
                    } else {
                        Button("Find DORM-E") { store.autoConnect(); dismiss() }
                    }
                }

                Section("Wi-Fi") {
                    if let n = store.state?.network, store.phase == .connected {
                        LabeledContent("Network", value: n.wifiSsid ?? "Not connected")
                        NavigationLink("Networks") { WifiNetworksView() }
                    }
                    Button("Set up over Bluetooth") { showBluetooth = true }
                    if let hot = store.hotspot {
                        LabeledContent("DORM-E's own Wi-Fi", value: hot.ssid)
                        HotspotHint(ssid: hot.ssid, password: hot.password)
                    }
                }

                Section("Remote access") {
                    let remote = store.state?.network.remote
                    LabeledContent("Status", value: remote?.online == true ? (remote?.name ?? "On")
                                    : (remote?.needsSignIn == true ? "Sign-in needed" : "Off"))
                    if store.phase == .connected && remote?.online != true {
                        Button(remote?.needsSignIn == true ? "Sign in to Tailscale" : "Turn on") {
                            Task {
                                let ack = await store.enableRemote()
                                if let url = ack.result.lookup("login_url")?.string, let u = URL(string: url) { openURL(u) }
                                else { note = ack.ok ? "Remote access is on." : ack.message }
                            }
                        }
                    }
                }

                if store.phase == .connected {
                    Section {
                        NavigationLink("Paired phones") { PairedPhonesView() }
                        Button("Show code on DORM-E") { Task { _ = await store.showPairingCode() } }
                    } header: { Text("Pairing") }
                    Section("System") {
                        Button("Restart robot software") { Task { note = (await store.restartService("dorme-coordinator")).ok ? "Restarting" : "Refused" } }
                        Button("Restart motor link") { Task { note = (await store.restartService("dorme-linkd")).ok ? "Restarting" : "Refused" } }
                        Button("Reboot") { confirm = "reboot" }
                        Button("Power off", role: .destructive) { confirm = "poweroff" }
                    }
                }

                if store.phase == .connected && !store.isDemo {
                    Section {
                        InterviewModeRow()
                    } header: {
                        Text("AI")
                    } footer: {
                        Text("Dorm-e answers only when you say “Hey Dorm-e”, or a follow-up within 8 seconds of its answer. No chat starters, greetings, questions back, sounds, room listening or personal memories. Alarms and reminders wait until you turn it off; timers you ask for still ring.")
                    }
                }

                Section {
                    NavigationLink {
                        AIUsageView()
                    } label: {
                        Label("AI usage", systemImage: "chart.bar.xaxis")
                    }
                } header: {
                    if store.phase != .connected || store.isDemo { Text("AI") }
                } footer: {
                    Text("Requests, tokens, speech and camera use, response times, quotas and spending for Groq, Gemini and OpenRouter. Free tiers only.")
                }

                Section("Demo") {
                    if store.isDemo {
                        Button("Scenarios") { store.showDemoControls = true; dismiss() }
                        Button("Exit demo") { store.disconnect(); dismiss() }
                    } else {
                        Button("Try the demo") { store.startDemo(); dismiss() }
                    }
                }
                if let note { Section { Text(note).foregroundStyle(.secondary) } }
            }
            .navigationTitle("Settings")
            .navigationBarTitleDisplayMode(.inline)
            .toolbar { ToolbarItem(placement: .confirmationAction) { Button("Done") { dismiss() } } }
            .sheet(isPresented: $showBluetooth) { BluetoothSetupView() }
            .confirmationDialog(confirm == "reboot" ? "Reboot DORM-E?" : "Power off DORM-E?",
                                isPresented: Binding(get: { confirm != nil }, set: { if !$0 { confirm = nil } }),
                                titleVisibility: .visible) {
                Button(confirm == "reboot" ? "Reboot" : "Power off", role: .destructive) {
                    let action = confirm ?? "reboot"
                    Task { note = (await store.power(action)).ok ? "Done" : "Refused" }
                }
            }
        }
    }
}

/// Interview mode switch (2026-12-08). Shows the robot's real mode: read when the row appears, and after a switch
/// the mode the robot reports back (on failure the switch goes back and says why).
struct InterviewModeRow: View {
    @Environment(RobotStore.self) private var store
    @State private var on = false
    @State private var known = false
    @State private var busy = false
    @State private var problem: String?

    var body: some View {
        Toggle(isOn: Binding(get: { on }, set: { change($0) })) {
            Label("Interview mode", systemImage: "mic.fill")
        }
        .disabled(!known || busy)
        .accessibilityIdentifier("interviewModeToggle")
        .task { await load() }
        if busy {
            Text(on ? "Turning on…" : "Turning off…").font(.footnote).foregroundStyle(.secondary)
        } else if let problem {
            Text(problem).font(.footnote).foregroundStyle(.red)
        } else if known && on {
            Text("On: Dorm-e only answers its name and quick follow-ups.").font(.footnote).foregroundStyle(.secondary)
        }
    }

    private func load() async {
        if let mode = await store.aiMode() {
            on = mode.interview
            known = true
            problem = nil
        } else {
            known = false
            problem = "Can't read the mode from DORM-E. Is its AI service running?"
        }
    }

    private func change(_ value: Bool) {
        let old = on
        on = value
        busy = true
        Task {
            let ack = await store.setInterviewMode(value)
            busy = false
            if ack.ok {
                on = ack.result.lookup("interview")?.bool ?? value
                problem = nil
            } else {
                on = old
                problem = ack.message.isEmpty ? "DORM-E did not switch modes." : ack.message
            }
        }
    }
}

/// The robot's Wi-Fi: current, saved and visible networks; add one with or without switching to it (rev 2026-11-29:
/// MAC for campus registration, security of each saved network, order, connection check, maintenance network).
struct WifiNetworksView: View {
    @Environment(RobotStore.self) private var store
    @State private var status: WifiStatus?
    @State private var visible: [VisibleNetwork] = []
    @State private var scanning = false
    @State private var adding: WifiCredentials?
    @State private var hotspot: HotspotInfo?
    @State private var message: String?

    var body: some View {
        List {
            Section {
                LabeledContent("Network", value: status?.ssid ?? (status?.hotspotActive == true ? "Maintenance network" : "Not connected"))
                if let ip = status?.ipv4?.first { LabeledContent("Address", value: ip) }
                MacAddressRow(mac: status?.mac, registerURL: (visible.first { $0.ssid == status?.ssid }?.preset
                                                              ?? visible.compactMap(\.preset).first)?.registerUrl)
                if status?.macRandom == true {
                    Text("This MAC is randomised, so campus registration will not stick. Re-add the network from this app (DORM-E now pins the fixed MAC).")
                        .font(.footnote).foregroundStyle(Theme.warn)
                }
                NavigationLink("Check DORM-E's connection") { WifiDiagnosticsView() }
            } header: { Text("This robot") }
            if let saved = status?.saved, !saved.isEmpty {
                Section {
                    ForEach(Array(saved.enumerated()), id: \.element.id) { index, n in
                        HStack {
                            VStack(alignment: .leading, spacing: 2) {
                                Text(n.ssid)
                                if n.verified == false {
                                    Text("Does not check the server certificate. Add it again to fix.")
                                        .font(.caption).foregroundStyle(Theme.warn)
                                } else if n.pinned == true {
                                    Text("Certificate you confirmed").font(.caption).foregroundStyle(.secondary)
                                }
                            }
                            Spacer()
                            if n.ssid == status?.ssid { Image(systemName: "checkmark").foregroundStyle(Theme.good) }
                            if index > 0 {
                                Button("Move up") {
                                    Task {
                                        _ = await store.setWifiPriority(n.ssid, min(100, (saved.first?.priority ?? 0) + 1))
                                        await load()
                                    }
                                }
                                .buttonStyle(.borderless)
                            }
                        }
                        .swipeActions {
                            if n.ssid != status?.ssid {
                                Button("Forget", role: .destructive) {
                                    Task { _ = await store.forgetWifi(n.ssid); await load() }
                                }
                            }
                        }
                    }
                } header: { Text("Saved (tried top first)") }
            }
            Section {
                ForEach(visible) { n in
                    Button { adding = credentials(for: n) } label: {
                        HStack {
                            Text(n.ssid).foregroundStyle(Theme.ink)
                            Spacer()
                            if n.security != "open" { Image(systemName: "lock.fill").font(.caption).foregroundStyle(.secondary) }
                            Image(systemName: n.signal > 33 ? "wifi" : "wifi.exclamationmark").foregroundStyle(.secondary)
                        }
                    }
                }
                Button("Other network") { adding = WifiCredentials(ssid: "", kind: .personal) }
            } header: {
                HStack { Text("Nearby"); if scanning { ProgressView().controlSize(.small) } }
            }
            Section {
                if hotspot?.active == true {
                    LabeledContent("Maintenance network", value: hotspot?.ssid ?? "")
                    Button("Stop it") { Task { _ = await store.maintenanceNetwork(start: false); await load() } }
                } else {
                    Button("Start maintenance network (20 min)") {
                        Task {
                            let ack = await store.maintenanceNetwork(start: true)
                            message = ack.ok ? "DORM-E is leaving this Wi-Fi to start its own network. Join it from the device doing the update." : ack.message
                        }
                    }
                    .disabled(hotspot?.policy == "off")
                }
                Picker("Start on its own", selection: Binding(get: { hotspot?.policy ?? "on_request" }, set: { value in
                    Task { _ = await store.setHotspotPolicy(value); await load() }
                })) {
                    Text("Only when asked").tag("on_request")
                    Text("After 2 min without Wi-Fi").tag("auto")
                    Text("Never").tag("off")
                }
                if let message { Text(message).font(.footnote).foregroundStyle(.secondary) }
            } header: { Text("Maintenance network") } footer: {
                Text("DORM-E's own Wi-Fi, for updates and firmware flashing where no other network works. Many campuses do not allow personal access points; ask campus IT first. Bluetooth recovery works without it.")
            }
        }
        .navigationTitle("Networks")
        .task { await load() }
        .refreshable { await load() }
        .sheet(item: Binding(get: { adding.map(AddingNetwork.init) }, set: { adding = $0?.creds })) { item in
            AddNetworkSheet(creds: item.creds, preset: visible.first { $0.ssid == item.creds.ssid }?.preset) { await load() }
        }
    }

    private func credentials(for n: VisibleNetwork) -> WifiCredentials {
        var c = WifiCredentials(ssid: n.ssid, kind: n.security == "enterprise" ? .enterprise :
                                    (n.security == "open" ? .open : (n.security == "wpa3" ? .wpa3 : .personal)))
        c.apply(n.preset)
        return c
    }

    private func load() async {
        status = await store.wifiStatus()
        hotspot = await store.hotspotInfo()
        scanning = true
        visible = await store.wifiScan()
        scanning = false
    }
}

private struct AddingNetwork: Identifiable {
    let creds: WifiCredentials
    var id: String { creds.ssid.isEmpty ? "_other" : creds.ssid }
}

struct AddNetworkSheet: View {
    @Environment(RobotStore.self) private var store
    @Environment(\.dismiss) private var dismiss
    @State var creds: WifiCredentials
    var preset: NetworkPreset? = nil
    var done: () async -> Void
    @State private var joinNow = true
    @State private var message: String?
    @State private var joining = false
    @State private var cert: CertReview?
    @State private var trusting = false

    var body: some View {
        NavigationStack {
            Form {
                CredentialsForm(creds: $creds, preset: preset)
                Section {
                    Toggle("Switch to it now", isOn: $joinNow)
                    if let problem = creds.problem { Text(problem).font(.footnote).foregroundStyle(.secondary) }
                    if joining { HStack { ProgressView(); Text("DORM-E is joining") } }
                    if let message { Text(message).foregroundStyle(.secondary) }
                }
                if let cert {
                    CertReviewView(cert: cert, busy: trusting) { trust(cert) }
                }
            }
            .navigationTitle("Add network")
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .cancellationAction) { Button("Close") { dismiss() } }
                ToolbarItem(placement: .confirmationAction) {
                    Button("Save") { Task { await save() } }.disabled(creds.problem != nil || joining)
                }
            }
        }
    }

    private func save() async {
        let ack = await store.addWifi(creds, joinNow: joinNow)
        creds.password = ""
        guard ack.ok else { message = ack.message; return }
        if !joinNow {
            await done()
            dismiss()
            return
        }
        await follow()
    }

    /// Wait for the join; a new enterprise certificate comes back for review instead of being trusted silently.
    private func follow() async {
        joining = true
        defer { joining = false }
        for _ in 0..<30 {
            try? await Task.sleep(nanoseconds: 3_000_000_000)
            guard let r = await store.wifiResult(), let ok = r.ok else { continue }
            if ok {
                message = "DORM-E joined \(r.ssid ?? creds.ssid). If the app loses it, the network may keep devices apart: use Bluetooth or remote access."
                await done()
            } else if r.reason == "CERT_UNTRUSTED" {
                cert = await store.pendingCert()
                message = r.message
            } else {
                message = r.message ?? "Could not join."
            }
            return
        }
        message = "DORM-E changed networks or stopped answering. If it joined another network, reconnect from the home screen."
    }

    private func trust(_ c: CertReview) {
        trusting = true
        Task {
            let ack = await store.trustCert(ssid: c.ssid ?? creds.ssid, sha256: c.sha256)
            trusting = false
            if ack.ok {
                cert = nil
                await follow()
            } else {
                message = ack.message
            }
        }
    }
}

/// GET /api/v1/network/diagnose over Wi-Fi.
struct WifiDiagnosticsView: View {
    @Environment(RobotStore.self) private var store
    @State private var report: NetworkDiagnosis?
    @State private var loading = false

    var body: some View {
        Form {
            if let report {
                DiagnosticsList(checks: report.checks, verdict: report.verdict, note: report.isolationNote)
            } else if loading {
                HStack { ProgressView(); Text("Checking (up to 30 s)") }
            } else {
                Text("No answer from DORM-E.")
            }
            Button("Check again") { Task { await load() } }.disabled(loading)
        }
        .navigationTitle("Connection check")
        .task { await load() }
    }

    private func load() async {
        loading = true
        report = await store.wifiDiagnose()
        loading = false
    }
}

/// Phones paired with DORM-E; add another (opens Bluetooth pairing for 5 minutes) or forget one.
struct PairedPhonesView: View {
    @Environment(RobotStore.self) private var store
    @State private var phones: PairedPhones?
    @State private var note: String?

    var body: some View {
        Form {
            Section {
                ForEach(phones?.phones ?? []) { phone in
                    HStack {
                        VStack(alignment: .leading) {
                            Text(phone.name ?? "Phone")
                            if let t = phone.createdAt {
                                Text(Date(timeIntervalSince1970: t), style: .date).font(.caption).foregroundStyle(.secondary)
                            }
                        }
                        Spacer()
                        if phone.id == phones?.this {
                            Text("This phone").foregroundStyle(.secondary)
                        } else {
                            Button("Forget", role: .destructive) {
                                Task {
                                    note = (await store.forgetPhone(phone.id)).ok ? "Forgotten." : "Could not forget it."
                                    phones = await store.pairedPhones()
                                }
                            }
                        }
                    }
                }
            } footer: {
                Text("To add a phone, open the DORM-E app on it near the robot and tap Pair over Bluetooth. It needs the code DORM-E shows on its screen.")
            }
            if let note { Section { Text(note).foregroundStyle(.secondary) } }
        }
        .navigationTitle("Paired phones")
        .task { phones = await store.pairedPhones() }
    }
}
