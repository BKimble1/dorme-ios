import SwiftUI
import DORMEKit

/// Put DORM-E on Wi-Fi, or recover it, over Bluetooth (2026-11-26; recovery rev 2026-11-29). Nothing has to be opened
/// or plugged in. A phone that paired before reconnects with its own pairing; a new phone pairs with the code on
/// DORM-E's screen. That session's key seals passwords and commands before they leave the phone (DORMEKit BLEPairing).
/// If a new network fails, the robot goes back to the old one. Robot side: pi/dorme_coord/ble_bridge.py.
struct BluetoothSetupView: View {
    @Environment(RobotStore.self) private var store
    @Environment(\.dismiss) private var dismiss
    @State private var robotID: UUID?
    @State private var resumeMessage: String?
    @State private var resuming = false
    @State private var creds: WifiCredentials?
    @State private var sent = false
    @State private var saved: [[Any]] = []
    @State private var diagnosis: BLEDiagnosis?
    @State private var diagnosing = false
    @State private var cert: CertReview?
    @State private var trusting = false
    @State private var hotspot: [String: Any]?
    @State private var toolMessage: String?
    @State private var presets: [String: NetworkPreset] = [:]

    private var paired: Bool { robotID.map { store.ble.pairedOverBluetooth.contains($0) } ?? false }
    private var device: BLEScanner.Nearby? { robotID.flatMap { id in store.ble.devices.first { $0.id == id } } }

    var body: some View {
        NavigationStack {
            Form {
                if robotID == nil {
                    chooseRobot
                } else if !paired {
                    statusSection
                    pairStep
                } else if sent {
                    Section { result }
                    if let cert { CertReviewView(cert: cert, busy: trusting) { trust(cert) } }
                } else if let binding = Binding($creds) {
                    CredentialsForm(creds: binding, preset: presets[creds?.ssid ?? ""])
                    Section {
                        Button("Join") { send() }.disabled(creds?.problem != nil)
                        if let problem = creds?.problem { Text(problem).font(.footnote).foregroundStyle(.secondary) }
                        Button("Back") { creds = nil }
                    }
                } else {
                    statusSection
                    chooseNetwork
                    savedSection
                    toolsSection
                }
            }
            .navigationTitle("Wi-Fi setup")
            .navigationBarTitleDisplayMode(.inline)
            .toolbar { ToolbarItem(placement: .cancellationAction) { Button("Close") { dismiss() } } }
            .onAppear {
                store.ble.start()
                if robotID == nil, store.ble.devices.count == 1 { robotID = store.ble.devices[0].id }
            }
            .onChange(of: store.ble.devices.count) { _, n in
                if robotID == nil, n == 1 { robotID = store.ble.devices[0].id }
            }
            .onChange(of: paired) { _, now in
                if now, let id = robotID { store.ble.scanNetworks(id); Task { await loadSaved() } }
            }
            .onChange(of: robotID) { _, id in
                if let id, paired, store.ble.networks[id] == nil { store.ble.scanNetworks(id) }
            }
            .onChange(of: device?.canPair ?? false) { _, can in
                if can { Task { await autoResume() } }
            }
            .onChange(of: resultReason) { _, reason in
                if reason == "CERT_UNTRUSTED" { Task { await loadCert() } }
            }
            .task {
                if let id = robotID, paired, store.ble.networks[id] == nil { store.ble.scanNetworks(id) }
                await autoResume()
            }
        }
    }

    private var resultReason: String? { robotID.flatMap { store.ble.results[$0]?.reason } }

    // MARK: steps

    @ViewBuilder private var chooseRobot: some View {
        Section {
            if store.ble.devices.isEmpty {
                HStack { ProgressView(); Text("Searching nearby (\(store.ble.radio))") }
            }
            ForEach(store.ble.devices) { d in
                Button { robotID = d.id } label: {
                    HStack {
                        Text(d.name)
                        Spacer()
                        Text(d.netInfo?.summary ?? d.wifiName ?? "No Wi-Fi").foregroundStyle(.secondary)
                    }
                }
            }
        } header: { Text("Nearby") } footer: { Text("Keep the phone within a few metres of DORM-E.") }
    }

    @ViewBuilder private var statusSection: some View {
        if let d = device {
            Section {
                LabeledContent("Network", value: d.netInfo?.summary ?? d.wifiName ?? "Unknown")
                if let ip = d.netInfo?.ip ?? d.wifiIP { LabeledContent("Address", value: ip) }
                MacAddressRow(mac: d.netInfo?.mac,
                              registerURL: (d.netInfo?.ssid.flatMap { presets[$0] } ?? presets.values.first)?.registerUrl)
                if d.netInfo?.maintenance == true {
                    Label("Motors locked while DORM-E is being set up", systemImage: "lock.fill").foregroundStyle(Theme.warn)
                }
            } header: { Text("DORM-E") } footer: {
                Text("Campus networks that register devices by MAC need the address above. It does not change.")
            }
        }
    }

    @ViewBuilder private var pairStep: some View {
        if store.hasPairingToken {
            Section {
                Button(resuming ? "Reconnecting" : "Reconnect with this phone's pairing") { Task { await resume() } }
                    .disabled(resuming || !(device?.canPair ?? false))
                if let resumeMessage { Text(resumeMessage).font(.footnote).foregroundStyle(.secondary) }
            } footer: {
                Text("This phone paired with DORM-E before, so no code is needed. Works even when DORM-E has no Wi-Fi at all.")
            }
        }
        Section {
            if let id = robotID { BluetoothPairCard(robotID: id) }
        } footer: {
            Text("New phone: pairing needs the code DORM-E shows on its screen, so only someone who can see the robot can pair.")
        }
    }

    @ViewBuilder private var chooseNetwork: some View {
        let id = robotID
        let list = id.flatMap { store.ble.networks[$0] } ?? []
        let looking = id.map { store.ble.scanning.contains($0) } ?? false
        Section {
            if list.isEmpty {
                HStack {
                    if looking { ProgressView() }
                    Text(looking ? "DORM-E is looking for networks" : "No networks yet")
                }
            }
            ForEach(list) { n in
                Button { choose(n.ssid, security: n.security) } label: {
                    HStack {
                        Text(n.ssid)
                        Spacer()
                        if n.security != "open" { Image(systemName: "lock.fill").foregroundStyle(.secondary) }
                        if let s = n.signal { Text("\(s)%").foregroundStyle(.secondary).monospacedDigit() }
                    }
                }
            }
            Button("Other network…") { creds = WifiCredentials(ssid: "", kind: .personal) }
            Button("Look again") { if let id { store.ble.scanNetworks(id) } }
        } header: { Text("Networks DORM-E can see") } footer: {
            Text("iPhone hotspot: turn on Settings > Personal Hotspot (and Maximise Compatibility), then pick it here. On campus, pick the secure network and sign in with your school username.")
        }
    }

    @ViewBuilder private var savedSection: some View {
        if !saved.isEmpty {
            Section {
                ForEach(Array(saved.enumerated()), id: \.offset) { index, row in
                    let ssid = row.first as? String ?? "?"
                    let verified = row.count > 3 ? row[3] as? Bool : nil
                    HStack {
                        VStack(alignment: .leading) {
                            Text(ssid)
                            if verified == false {
                                Text("Does not check the server certificate. Join it again here to fix.")
                                    .font(.caption).foregroundStyle(Theme.warn)
                            }
                        }
                        Spacer()
                        if index > 0 {
                            Button("Move up") { Task { await moveUp(ssid) } }.buttonStyle(.borderless)
                        }
                    }
                    .swipeActions {
                        Button("Forget", role: .destructive) { Task { await forget(ssid) } }
                    }
                }
            } header: { Text("Saved on DORM-E (tried top first)") }
        }
    }

    @ViewBuilder private var toolsSection: some View {
        if let diagnosis {
            DiagnosticsList(checks: diagnosis.checks, verdict: diagnosis.verdict,
                            note: "If the app cannot reach DORM-E on the same network, the network probably keeps devices apart (common on campus). Use remote access, an iPhone hotspot or Bluetooth.")
        }
        Section {
            Button(diagnosing ? "Checking (up to 30 s)" : "Check DORM-E's connection") { Task { await diagnose() } }
                .disabled(diagnosing)
            if let hotspot, let ssid = hotspot["ssid"] as? String {
                LabeledContent("Network", value: ssid)
                if let psk = hotspot["psk"] as? String { LabeledContent("Password", value: psk).textSelection(.enabled) }
                LabeledContent("DORM-E at", value: hotspot["ip"] as? String ?? "10.42.0.1")
                Button("Stop maintenance network") { Task { await maintenanceNetwork(start: false) } }
            } else {
                Button("Start maintenance network (20 min)") { Task { await maintenanceNetwork(start: true) } }
            }
            if let toolMessage { Text(toolMessage).font(.footnote).foregroundStyle(.secondary) }
        } header: { Text("Tools") } footer: {
            Text("The maintenance network is DORM-E's own Wi-Fi for updates and firmware flashing where there is no other network. It stops by itself. Ask campus IT before using it on campus: many campuses do not allow personal access points.")
        }
    }

    @ViewBuilder private var result: some View {
        let r = robotID.flatMap { store.ble.results[$0] }
        switch r?.ok {
        case .some(true):
            Label("DORM-E joined \(r?.ssid ?? creds?.ssid ?? "the network")", systemImage: "checkmark.circle.fill").foregroundStyle(Theme.good)
            if let ip = r?.ipv4 { LabeledContent("Address", value: ip) }
            Button("Connect") {
                if let ip = r?.ipv4 { store.connect(host: ip, port: store.savedPort) } else { store.autoConnect() }
                dismiss()
            }
            Text("If the app cannot reach DORM-E now, this network may keep devices apart. Bluetooth and remote access still work.")
                .font(.footnote).foregroundStyle(.secondary)
        case .some(false):
            Label(r?.message ?? "Could not join", systemImage: "xmark.circle.fill").foregroundStyle(Theme.bad)
            if r?.reason == "CERT_UNTRUSTED", cert == nil { HStack { ProgressView(); Text("Getting the certificate") } }
            Button("Try again") {
                if let id = robotID { store.ble.clearResult(id) }
                cert = nil
                sent = false
            }
        default:
            HStack { ProgressView(); Text(r?.message ?? "Joining") }
        }
    }

    // MARK: actions

    private func choose(_ ssid: String, security: String) {
        var c = WifiCredentials(ssid: ssid, kind: security == "enterprise" ? .enterprise :
                                    (security == "open" ? .open : (security == "wpa3" ? .wpa3 : .personal)))
        c.apply(presets[ssid])
        creds = c
    }

    private func autoResume() async {
        guard robotID != nil, !paired, store.hasPairingToken, device?.canPair == true, !resuming,
              resumeMessage == nil else { return }
        await resume()
    }

    private func resume() async {
        guard let id = robotID else { return }
        resuming = true
        resumeMessage = await store.resumeBluetooth(id)
        resuming = false
        store.ble.refreshNetInfo(id)
    }

    private func loadSaved() async {
        guard let id = robotID else { return }
        if presets.isEmpty { presets = NetworkPreset.parse((await store.ble.command(id, ["op": "wifi.presets"])).result) }
        let reply = await store.ble.command(id, ["op": "wifi.saved"])
        saved = ((reply.result as? [String: Any])?["saved"] as? [[Any]]) ?? []
    }

    private func moveUp(_ ssid: String) async {
        guard let id = robotID else { return }
        let top = (saved.first?.count ?? 0) > 1 ? (saved.first?[1] as? Int ?? 0) : 0
        let reply = await store.ble.command(id, ["op": "wifi.priority", "ssid": ssid, "priority": min(100, top + 1)])
        toolMessage = reply.ok ? nil : reply.error
        await loadSaved()
    }

    private func forget(_ ssid: String) async {
        guard let id = robotID else { return }
        let reply = await store.ble.command(id, ["op": "wifi.forget", "ssid": ssid])
        toolMessage = reply.ok ? "Forgotten." : reply.error
        await loadSaved()
    }

    private func diagnose() async {
        guard let id = robotID else { return }
        diagnosing = true
        let reply = await store.ble.command(id, ["op": "wifi.diagnose"])
        diagnosing = false
        if reply.ok, let d = BLEDiagnosis(reply.result) { diagnosis = d } else { toolMessage = reply.error }
        store.ble.refreshNetInfo(id)
    }

    private func maintenanceNetwork(start: Bool) async {
        guard let id = robotID else { return }
        let request: [String: Any] = start ? ["op": "hotspot.start", "minutes": 20] : ["op": "hotspot.stop"]
        let reply = await store.ble.command(id, request)
        if reply.ok {
            hotspot = start ? reply.result as? [String: Any] : nil
            toolMessage = start ? "Join this network from the phone or laptop that will do the update. DORM-E leaves its current Wi-Fi while it runs." : "Stopping."
        } else {
            toolMessage = reply.error
        }
    }

    private func loadCert() async {
        guard let id = robotID else { return }
        let reply = await store.ble.command(id, ["op": "wifi.pending_cert"])
        if reply.ok { cert = CertReview(compact: reply.result) }
    }

    private func trust(_ c: CertReview) {
        guard let id = robotID, let ssid = c.ssid ?? creds?.ssid else { return }
        trusting = true
        Task {
            let reply = await store.ble.command(id, ["op": "wifi.trust", "ssid": ssid, "sha256": c.sha256])
            trusting = false
            if reply.ok {
                cert = nil
                store.ble.setResult(id, .init(ok: nil, message: "Joining with the trusted certificate", ssid: ssid))
                await pollResult(id)
            } else {
                toolMessage = reply.error
            }
        }
    }

    /// The robot joins in the background (up to 30 s, plus 40 s if it rolls back); ask for the outcome.
    private func pollResult(_ id: UUID) async {
        for _ in 0..<30 {
            try? await Task.sleep(nanoseconds: 3_000_000_000)
            let reply = await store.ble.command(id, ["op": "wifi.result"])
            guard reply.ok, let r = reply.result as? [String: Any] else { continue }
            if let ok = r["ok"] as? Bool {
                store.ble.setResult(id, .init(ok: ok, message: r["message"] as? String, ssid: r["ssid"] as? String,
                                              ipv4: (r["ipv4"] as? [String])?.first, reason: r["reason"] as? String))
                return
            }
        }
        store.ble.setResult(id, .init(ok: false, message: "No answer from DORM-E about the join. Check again."))
    }

    private func send() {
        guard let id = robotID, let c = creds, c.problem == nil else { return }
        guard store.ble.sendWifi(id, credentials: c.dictionary) else { sent = true; return }
        creds?.password = ""
        sent = true
    }
}
