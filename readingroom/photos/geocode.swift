// Reverse-geocode cell centres with Apple's own geocoder (CLGeocoder). Keyless; throttled, resumable.
// Completion handlers arrive on the main queue, so the wait spins the run loop (a semaphore would deadlock).
// usage: swift geocode.swift cells.json places-cache.json
import Foundation
import CoreLocation

let args = CommandLine.arguments
let cells = try! JSONSerialization.jsonObject(with: Data(contentsOf: URL(fileURLWithPath: args[1]))) as! [[String: Any]]
let cacheURL = URL(fileURLWithPath: args[2])
var cache: [String: Any] = (try? JSONSerialization.jsonObject(with: Data(contentsOf: cacheURL))) as? [String: Any] ?? [:]
let geocoder = CLGeocoder()

func save() {
  let d = try! JSONSerialization.data(withJSONObject: cache, options: [.prettyPrinted, .sortedKeys])
  try! d.write(to: cacheURL)
}

for c in cells {
  let key = c["key"] as! String
  if cache[key] != nil { continue }
  let loc = CLLocation(latitude: c["lat"] as! Double, longitude: c["lon"] as! Double)
  var tries = 0
  while true {
    var finished = false
    var rec: [String: Any]? = nil
    var failed = false
    geocoder.reverseGeocodeLocation(loc, preferredLocale: Locale(identifier: "en_US")) { marks, err in
      if let e = err as NSError? {
        if e.code == CLError.network.rawValue { failed = true } else { rec = ["none": true, "err": e.code] }
      } else if let m = marks?.first {
        rec = ["locality": m.locality ?? "", "sublocality": m.subLocality ?? "",
               "admin": m.administrativeArea ?? "", "subadmin": m.subAdministrativeArea ?? "",
               "country": m.country ?? "", "cc": m.isoCountryCode ?? "",
               "name": m.name ?? "", "ocean": m.ocean ?? "", "water": m.inlandWater ?? "",
               "tz": m.timeZone?.identifier ?? ""]
      }
      finished = true
    }
    while !finished { RunLoop.main.run(until: Date(timeIntervalSinceNow: 0.1)) }
    if let r = rec { cache[key] = r; save(); print(key, r["locality"] ?? r); break }
    tries += 1
    let wait = min(60.0, 5.0 * Double(tries))
    print(key, "throttled; waiting", wait); fflush(stdout)
    Thread.sleep(forTimeInterval: wait)
  }
  fflush(stdout)
  Thread.sleep(forTimeInterval: 1.3)
}
print("done", cache.count)
