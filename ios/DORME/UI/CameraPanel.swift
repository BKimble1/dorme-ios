import SwiftUI
import DORMEKit

/// Camera view. Real robot: MJPEG from the coordinator. Demo: a synthetic, labelled picture.
/// Unavailable: says why. The OV5647 is mounted portrait and which way is up is not verified yet,
/// so frames are rotated only when the robot reports a rotation, and a badge says so otherwise.
@MainActor
struct CameraPanel: View {
    var large = false
    @Environment(RobotStore.self) private var store
    @State private var stream = MJPEGStream()

    private var camera: Peripheral? { store.state?.peripherals.camera }

    var body: some View {
        ZStack {
            RoundedRectangle(cornerRadius: Theme.radius, style: .continuous).fill(Color.black.opacity(0.88))
            content
        }
        .aspectRatio(large ? 3.0 / 4.0 : 4.0 / 3.0, contentMode: .fit)
        .clipShape(RoundedRectangle(cornerRadius: Theme.radius, style: .continuous))
        .overlay(alignment: .topLeading) { badges.padding(12) }
        .staleness(store.dimmed)
        .onAppear(perform: startIfNeeded)
        .onDisappear { stream.stop() }
        .onChange(of: camera?.status) { _, _ in startIfNeeded() }
        .task { await keepStreaming() }
        .accessibilityElement(children: .combine)
        .accessibilityLabel("Camera")
    }

    @ViewBuilder private var content: some View {
        if let cam = camera, cam.isUsable {
            if store.isDemo {
                DemoCameraPicture()
            } else if let img = stream.image {
                // 2026-11-30: turn the picture by its orientation flag (no pixel copy), so layout and cropping
                // follow the turned picture; rotationEffect turned it after layout and mis-cropped 90/270.
                Image(uiImage: Self.oriented(img, cam.rotationDeg)).resizable().scaledToFill()
            } else if case .failed(let why) = stream.status {
                unavailable(why)
            } else {
                ProgressView().tint(.white)
            }
        } else {
            unavailable(camera?.reason ?? (store.state == nil ? "No data from the robot yet." : "Camera unavailable."))
        }
    }

    private func unavailable(_ reason: String) -> some View {
        // Black, as a camera with no picture looks, with the reason in small type (2026-11-30: the owner could
        // not tell why the camera was off; the reason had been for VoiceOver only).
        VStack(spacing: 8) {
            Image(systemName: "video.slash").font(.title2).foregroundStyle(.white.opacity(0.35))
            Text(reason).font(.caption2).foregroundStyle(.white.opacity(0.5))
                .multilineTextAlignment(.center).lineLimit(3).padding(.horizontal, 16)
        }
        .accessibilityElement(children: .ignore)
        .accessibilityLabel("No camera. \(reason)")
    }

    @ViewBuilder private var badges: some View {
        HStack(spacing: 6) {
            if let cam = camera, cam.status == "simulated" || store.isDemo {
                Pill(text: "Simulated", symbol: "sparkles", level: .simulated, filled: true)
            }
            if !store.isDemo, stream.image != nil, stream.status != .playing {
                Pill(text: "Reconnecting", symbol: "arrow.clockwise")      // last picture shown is not live
            }
            if let cam = camera, cam.isUsable, cam.rotationVerified != true, !store.isDemo {
                Pill(text: "Orientation unverified", symbol: "rotate.right")
            }
        }
    }

    private func startIfNeeded() {
        guard !store.isDemo, let cam = camera, cam.isUsable, let path = cam.streamPath,
              let client = store.network, stream.status == .idle else { return }
        streamClient = ObjectIdentifier(client)
        startedAt = Date()
        stream.start(client.cameraRequest(path: String(path.drop(while: { $0 == "/" }))))
    }

    /// Clockwise degrees from the robot (`rotation_deg`) as a UIImage orientation.
    static func oriented(_ img: UIImage, _ degrees: Int?) -> UIImage {
        guard let cg = img.cgImage else { return img }
        let o: UIImage.Orientation
        switch ((degrees ?? 0) % 360 + 360) % 360 {
        case 90: o = .right
        case 180: o = .down
        case 270: o = .left
        default: return img
        }
        return UIImage(cgImage: cg, scale: img.scale, orientation: o)
    }

    @State private var streamClient: ObjectIdentifier?
    @State private var startedAt = Date.distantPast
    @State private var failures = 0

    /// 2026-11-30: reconnect by itself. Before, a stream that failed or ended stayed failed until the camera's
    /// status changed or the view was reopened. Checks every second while the panel is on screen:
    /// failed -> retry after 1, 2, 4, 5 s; no new frame for 6 s, or still loading after 12 s -> restart;
    /// a different connection to the robot -> restart on it; camera no longer usable -> stop.
    private func keepStreaming() async {
        while !Task.isCancelled {
            try? await Task.sleep(nanoseconds: 1_000_000_000)
            guard !store.isDemo else { continue }
            guard let cam = camera, cam.isUsable, cam.streamPath != nil, let client = store.network else {
                if stream.status != .idle { stream.stop() }
                continue
            }
            let now = Date()
            switch stream.status {
            case .idle:
                startIfNeeded()
            case .failed:
                let wait = min(5.0, pow(2.0, Double(failures)))
                if now.timeIntervalSince(startedAt) >= wait {
                    failures += 1
                    stream.stop()
                    startIfNeeded()
                }
            case .loading:
                if now.timeIntervalSince(startedAt) > 12 { failures += 1; stream.stop(); startIfNeeded() }
            case .playing:
                failures = 0
                if let last = stream.lastFrameAt, now.timeIntervalSince(last) > 6 { stream.stop(); startIfNeeded() }
            }
            if streamClient != ObjectIdentifier(client), stream.status != .idle {
                stream.stop()
                startIfNeeded()
            }
        }
    }
}

/// Demo stand-in picture: a soft room scene with a moving ball. Obviously not a real image.
struct DemoCameraPicture: View {
    @Environment(\.accessibilityReduceMotion) private var reduceMotion

    var body: some View {
        TimelineView(.animation(minimumInterval: 1.0 / 15.0, paused: reduceMotion)) { ctx in
            let t = ctx.date.timeIntervalSinceReferenceDate
            GeometryReader { geo in
                ZStack {
                    LinearGradient(colors: [Color(red: 0.93, green: 0.90, blue: 0.85), Color(red: 0.80, green: 0.74, blue: 0.66)],
                                   startPoint: .top, endPoint: .bottom)
                    Rectangle().fill(Color(red: 0.62, green: 0.52, blue: 0.42))
                        .frame(height: geo.size.height * 0.35)
                        .frame(maxHeight: .infinity, alignment: .bottom)
                    Circle().fill(Theme.accent)
                        .frame(width: geo.size.width * 0.16)
                        .position(x: geo.size.width * (0.5 + 0.3 * sin(t * 0.9)), y: geo.size.height * 0.72)
                    Text("DEMO CAMERA · NOT A REAL IMAGE")
                        .font(.caption2.weight(.bold)).foregroundStyle(.white)
                        .padding(.horizontal, 10).padding(.vertical, 5)
                        .background(.black.opacity(0.55), in: Capsule())
                        .frame(maxHeight: .infinity, alignment: .bottom)
                        .padding(.bottom, 12)
                }
            }
        }
        .accessibilityLabel("Simulated camera picture")
    }
}
