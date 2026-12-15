import SwiftUI

struct SOCRing: View {
    var soc: Double?
    var lineWidth: CGFloat

    var body: some View {
        GeometryReader { geo in
            let side = min(geo.size.width, geo.size.height)
            ZStack {
                Circle().stroke(Color.secondary.opacity(0.2), lineWidth: lineWidth)
                Circle()
                    .trim(from: 0, to: min(max((soc ?? 0) / 100, 0), 1))
                    .stroke(Palette.soc(soc), style: StrokeStyle(lineWidth: lineWidth, lineCap: .round))
                    .rotationEffect(.degrees(-90))
                    .animation(.easeOut, value: soc)
                VStack(spacing: 0) {
                    Text(Fmt.pct(soc))
                        .font(.system(size: side * 0.25, weight: .bold, design: .rounded))
                        .monospacedDigit()
                        .minimumScaleFactor(0.5)
                    if side > 80 { Text("SOC").font(.caption2).foregroundStyle(.secondary) }
                }
            }
            .padding(lineWidth / 2)
            .frame(width: side, height: side)
        }
        .aspectRatio(1, contentMode: .fit)
    }
}
