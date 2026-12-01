import Foundation

struct RoutePoint: Equatable {
    let latitude: Double
    let longitude: Double

    private static func radians(_ angle: Double) -> Double { angle * .pi / 180 }
    private static let earthRadius = 6_371_008.8

    func distance(to other: Self) -> Double {
        let lat = Self.radians(latitude)
        let otherLat = Self.radians(other.latitude)
        let deltaLon = Self.radians(other.longitude - longitude)
        let a = pow(sin((otherLat - lat) / 2), 2) +
            cos(lat) * cos(otherLat) * pow(sin(deltaLon / 2), 2)
        return 2 * Self.earthRadius * asin(sqrt(min(1, max(0, a))))
    }

    func interpolated(to end: Self, fraction: Double) -> Self {
        if fraction <= 0 { return self }
        if fraction >= 1 { return end }
        let startLat = Self.radians(latitude)
        let endLat = Self.radians(end.latitude)
        let deltaLon = Self.radians(end.longitude - longitude)
        let bearing = atan2(sin(deltaLon) * cos(endLat),
                            cos(startLat) * sin(endLat) - sin(startLat) * cos(endLat) * cos(deltaLon))
        let distance = distance(to: end) * fraction / Self.earthRadius
        let newLat = asin(min(1, max(-1, sin(startLat) * cos(distance) + cos(startLat) * sin(distance) * cos(bearing))))
        let newLon = longitude + atan2(sin(bearing) * sin(distance) * cos(startLat),
                                       cos(distance) - sin(startLat) * sin(newLat)) * 180 / .pi
        let wrapped = (newLon + 540).truncatingRemainder(dividingBy: 360) - 180
        return Self(latitude: newLat * 180 / .pi, longitude: wrapped)
    }
}

struct RouteTimeline {
    let points: [RoutePoint]
    let duration: TimeInterval
    private let distances: [Double]

    var distance: Double { distances.last ?? 0 }

    init?(points: [RoutePoint], duration: TimeInterval) {
        guard points.count >= 2, duration.isFinite, duration > 0 else { return nil }
        var stations = [0.0]
        var path = [points[0]]
        for point in points.dropFirst() {
            let length = path[path.count - 1].distance(to: point)
            if length > 0.000_001 {
                stations.append(stations[stations.count - 1] + length)
                path.append(point)
            }
        }
        guard path.count >= 2 else { return nil }
        self.points = path
        self.duration = duration
        distances = stations
    }

    func position(at elapsed: TimeInterval) -> RoutePoint {
        if elapsed <= 0 { return points[0] }
        if elapsed >= duration { return points[points.count - 1] }
        let target = elapsed / duration * distance
        var lower = 0
        var upper = distances.count - 1
        while upper - lower > 1 {
            let middle = (lower + upper) / 2
            if distances[middle] <= target { lower = middle } else { upper = middle }
        }
        let fraction = (target - distances[lower]) / (distances[upper] - distances[lower])
        return points[lower].interpolated(to: points[upper], fraction: fraction)
    }
}
