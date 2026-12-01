import MapKit
import SwiftUI

private extension RoutePoint {
    init(_ coordinate: CLLocationCoordinate2D) {
        self.init(latitude: coordinate.latitude, longitude: coordinate.longitude)
    }

    var coordinate: CLLocationCoordinate2D {
        .init(latitude: latitude, longitude: longitude)
    }
}

struct PreviewScreen: View {
    @Environment(\.scenePhase) private var scenePhase
    @StateObject private var model = PreviewModel()

    var body: some View {
        GeometryReader { geometry in
            VStack(spacing: 0) {
                map.frame(height: max(220, geometry.size.height * 0.54))
                ScrollView {
                    controls.padding(16)
                }
                .background(.regularMaterial)
            }
        }
        .onChange(of: scenePhase) { _, phase in
            if phase != .active { model.pause() }
        }
    }

    private var map: some View {
        TimelineView(.animation(minimumInterval: 1.0 / 30, paused: model.beganAt == nil)) { _ in
            let time = model.currentElapsed
            MapReader { proxy in
                Map(position: $model.camera) {
                    if let line = model.line {
                        MapPolyline(line).stroke(.cyan, lineWidth: 5)
                    }
                    Marker("Start", systemImage: "flag", coordinate: model.start.coordinate)
                        .tint(.teal)
                    if let destination = model.destination {
                        Marker("Destination", systemImage: "flag.checkered", coordinate: destination.coordinate)
                            .tint(.orange)
                    }
                    if let route = model.route {
                        Annotation("Preview position", coordinate: route.position(at: time).coordinate) {
                            Circle()
                                .fill(.cyan)
                                .frame(width: 16, height: 16)
                                .overlay { Circle().stroke(.white, lineWidth: 2) }
                                .shadow(radius: 3)
                        }
                        .annotationTitles(.hidden)
                    }
                }
                .simultaneousGesture(SpatialTapGesture().onEnded { tap in
                    if let coordinate = proxy.convert(tap.location, from: .local) {
                        model.select(RoutePoint(coordinate), name: "Map pin")
                    }
                })
                .mapControls {
                    MapCompass()
                    MapScaleView()
                }
            }
            .onChange(of: time >= (model.route?.duration ?? .infinity)) { _, arrived in
                if arrived { model.pause() }
            }
        }
        .overlay(alignment: .topLeading) {
            Label("GeoSim Preview", systemImage: "location.circle")
                .font(.headline)
                .padding(10)
                .background(.regularMaterial, in: Capsule())
                .padding(12)
                .allowsHitTesting(false)
        }
    }

    private var controls: some View {
        VStack(alignment: .leading, spacing: 12) {
            Text("Route preview")
                .font(.title2.bold())
            Text("Playback stays inside this app.")
                .font(.subheadline)
                .foregroundStyle(.secondary)
            Picker("Point to select", selection: $model.pickingStart) {
                Text("Destination").tag(false)
                Text("Start").tag(true)
            }
            .pickerStyle(.segmented)
            HStack {
                TextField(model.pickingStart ? "Find a start" : "Find a destination", text: $model.query)
                    .textFieldStyle(.roundedBorder)
                    .onSubmit(model.search)
                Button("Search", action: model.search)
                    .disabled(model.query.trimmingCharacters(in: .whitespacesAndNewlines).count < 3 || model.searching)
            }
            ForEach(model.placeResults.indices, id: \.self) { index in
                let item = model.placeResults[index]
                Button {
                    model.select(RoutePoint(item.placemark.coordinate), name: item.name ?? "Selected place")
                } label: {
                    Label(item.name ?? "Selected place", systemImage: "mappin.circle")
                        .frame(maxWidth: .infinity, alignment: .leading)
                }
                .buttonStyle(.bordered)
            }
            if !model.destinationName.isEmpty {
                Label(model.destinationName, systemImage: "flag.checkered").font(.subheadline)
            }
            Picker("Travel mode", selection: $model.walking) {
                Text("Drive").tag(false)
                Text("Walk").tag(true)
            }
            .pickerStyle(.segmented)
            .onChange(of: model.walking) { _, _ in model.invalidateRoute() }
            HStack {
                Button(model.planning ? "Planning…" : "Plan Route", action: model.plan)
                    .buttonStyle(.borderedProminent)
                    .disabled(model.destination == nil || model.planning)
                if let route = model.route {
                    Button(model.beganAt != nil ? "Pause" : model.elapsed >= route.duration ? "Replay" : "Play") {
                        if model.beganAt != nil {
                            model.pause()
                        } else {
                            if model.elapsed >= route.duration { model.elapsed = 0 }
                            model.beganAt = ProcessInfo.processInfo.systemUptime
                        }
                    }
                    .buttonStyle(.bordered)
                    Button("Reset") {
                        model.beganAt = nil
                        model.elapsed = 0
                    }
                    .buttonStyle(.bordered)
                }
            }
            if let route = model.route {
                TimelineView(.periodic(from: .now, by: 0.25)) { _ in
                    let time = model.currentElapsed
                    VStack(alignment: .leading, spacing: 6) {
                        ProgressView(value: time, total: route.duration)
                        Text(Duration.seconds(max(0, route.duration - time)).formatted(.units(allowed: [.hours, .minutes, .seconds], width: .abbreviated)) + " remaining")
                            .font(.footnote.monospacedDigit())
                    }
                }
            }
            if !model.status.isEmpty {
                Text(model.status).font(.footnote).foregroundStyle(.secondary)
            }
        }
    }

}

@MainActor
private final class PreviewModel: ObservableObject {
    private static let cumming = RoutePoint(latitude: 34.2073196, longitude: -84.1401926)
    @Published var camera: MapCameraPosition = .region(MKCoordinateRegion(
        center: cumming.coordinate, latitudinalMeters: 7_000, longitudinalMeters: 7_000
    ))
    @Published var start = cumming
    @Published var destination: RoutePoint?
    @Published var destinationName = ""
    @Published var query = ""
    @Published var placeResults: [MKMapItem] = []
    private var searchTask: Task<Void, Never>?
    private var planTask: Task<Void, Never>?
    @Published var route: RouteTimeline?
    @Published var line: MKPolyline?
    @Published var elapsed: TimeInterval = 0
    @Published var beganAt: TimeInterval?
    @Published var pickingStart = false
    @Published var walking = false
    @Published var searching = false
    @Published var planning = false
    @Published var status = ""

    var currentElapsed: TimeInterval {
        let advanced = beganAt.map { ProcessInfo.processInfo.systemUptime - $0 } ?? 0
        return min(route?.duration ?? 0, elapsed + advanced)
    }

    func pause() {
        elapsed = currentElapsed
        beganAt = nil
    }

    func invalidateRoute() {
        planTask?.cancel()
        planning = false
        beganAt = nil
        elapsed = 0
        route = nil
        line = nil
        status = ""
    }

    func select(_ point: RoutePoint, name: String) {
        searchTask?.cancel()
        searching = false
        placeResults = []
        query = ""
        invalidateRoute()
        if pickingStart {
            start = point
            pickingStart = false
        } else {
            destination = point
            destinationName = name
        }
        camera = .region(MKCoordinateRegion(center: point.coordinate, latitudinalMeters: 4_000, longitudinalMeters: 4_000))
    }

    func search() {
        let term = query.trimmingCharacters(in: .whitespacesAndNewlines)
        guard term.count >= 3 else { return }
        searchTask?.cancel()
        searching = true
        placeResults = []
        status = ""
        searchTask = Task { @MainActor in
            let request = MKLocalSearch.Request()
            request.naturalLanguageQuery = term
            request.region = MKCoordinateRegion(center: start.coordinate, latitudinalMeters: 80_000, longitudinalMeters: 80_000)
            do {
                let matches = try await MKLocalSearch(request: request).start().mapItems
                guard !Task.isCancelled else { return }
                placeResults = Array(matches.prefix(5))
                if placeResults.isEmpty { status = "No matching places." }
            } catch {
                guard !Task.isCancelled else { return }
                status = "Search is unavailable. You can pick a point on the map."
            }
            searching = false
        }
    }

    func plan() {
        guard let destination else { return }
        invalidateRoute()
        planning = true
        planTask = Task { @MainActor in
            let request = MKDirections.Request()
            request.source = MKMapItem(placemark: MKPlacemark(coordinate: start.coordinate))
            request.destination = MKMapItem(placemark: MKPlacemark(coordinate: destination.coordinate))
            request.transportType = walking ? .walking : .automobile
            do {
                let directions = try await MKDirections(request: request).calculate()
                guard !Task.isCancelled else { return }
                guard let selected = directions.routes.first else {
                    status = "No route found between these points."
                    planning = false
                    return
                }
                let geometry = selected.polyline
                var coordinates = Array(repeating: CLLocationCoordinate2D(), count: geometry.pointCount)
                geometry.getCoordinates(&coordinates, range: NSRange(location: 0, length: geometry.pointCount))
                route = RouteTimeline(points: coordinates.map { RoutePoint($0) }, duration: selected.expectedTravelTime)
                if route == nil {
                    status = "Choose two different points for the route."
                } else {
                    line = geometry
                    camera = .rect(geometry.boundingMapRect)
                }
            } catch {
                guard !Task.isCancelled else { return }
                status = "Couldn’t plan the route. Check your connection and try again."
            }
            planning = false
        }
    }
}
