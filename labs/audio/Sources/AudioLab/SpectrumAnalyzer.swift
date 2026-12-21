import Foundation

/// Pure Swift spectrum analyzer using Hann-windowed radix-2 FFT and Goertzel probing.
public enum SpectrumAnalyzer {
    public static func analyze(
        buffer: PCMBuffer,
        silenceRMSThreshold: Double = 1e-4
    ) -> SpectrumSummary {
        let mono = buffer.monoSamples()
        guard !mono.isEmpty, buffer.sampleRate > 0 else {
            return SpectrumSummary(
                dominantFrequencyHz: 0,
                dominantMagnitude: 0,
                rmsAmplitude: 0,
                peakAmplitude: 0,
                isSilent: true
            )
        }

        var sumSquares = 0.0
        var peak = 0.0
        for s in mono {
            let d = Double(s)
            sumSquares += d * d
            let absVal = abs(d)
            if absVal > peak { peak = absVal }
        }
        let rms = sqrt(sumSquares / Double(mono.count))

        if rms < silenceRMSThreshold {
            return SpectrumSummary(
                dominantFrequencyHz: 0,
                dominantMagnitude: 0,
                rmsAmplitude: rms,
                peakAmplitude: peak,
                isSilent: true
            )
        }

        // Choose largest power-of-two window up to 4096 that fits in mono.count.
        var fftSize = 1
        let maxWindow = min(mono.count, 4096)
        while fftSize * 2 <= maxWindow {
            fftSize *= 2
        }
        guard fftSize >= 16 else {
            return SpectrumSummary(
                dominantFrequencyHz: 0,
                dominantMagnitude: 0,
                rmsAmplitude: rms,
                peakAmplitude: peak,
                isSilent: false
            )
        }

        // Apply Hann window to the first fftSize samples.
        var real = [Double](repeating: 0, count: fftSize)
        var imag = [Double](repeating: 0, count: fftSize)
        let denom = Double(fftSize - 1)
        for i in 0..<fftSize {
            let w = 0.5 * (1.0 - cos(2.0 * Double.pi * Double(i) / denom))
            real[i] = Double(mono[i]) * w
        }

        fft(&real, &imag)

        // Find peak bin in [1, fftSize / 2).
        let half = fftSize / 2
        var bestBin = 1
        var bestMag = 0.0
        var mags = [Double](repeating: 0, count: half)
        let norm = 2.0 / Double(fftSize)
        for k in 1..<half {
            let mag = hypot(real[k], imag[k]) * norm
            mags[k] = mag
            if mag > bestMag {
                bestMag = mag
                bestBin = k
            }
        }

        // Parabolic interpolation around bestBin for sub-bin frequency accuracy.
        var refinedBin = Double(bestBin)
        if bestBin > 1 && bestBin < half - 1 {
            let alpha = mags[bestBin - 1]
            let beta = mags[bestBin]
            let gamma = mags[bestBin + 1]
            let denomInterp = alpha - 2.0 * beta + gamma
            if abs(denomInterp) > 1e-12 {
                let delta = 0.5 * (alpha - gamma) / denomInterp
                refinedBin += max(-0.5, min(0.5, delta))
            }
        }

        let dominantHz = refinedBin * Double(buffer.sampleRate) / Double(fftSize)
        return SpectrumSummary(
            dominantFrequencyHz: dominantHz,
            dominantMagnitude: bestMag,
            rmsAmplitude: rms,
            peakAmplitude: peak,
            isSilent: false
        )
    }

    /// Measure normalized magnitude at a specific frequency using the Goertzel algorithm.
    public static func magnitude(at frequencyHz: Double, in buffer: PCMBuffer) -> Double {
        let mono = buffer.monoSamples()
        let n = mono.count
        guard n > 0, buffer.sampleRate > 0 else { return 0 }

        let k = frequencyHz * Double(n) / Double(buffer.sampleRate)
        let omega = 2.0 * Double.pi * k / Double(n)
        let coeff = 2.0 * cos(omega)

        var s0 = 0.0
        var s1 = 0.0
        var s2 = 0.0
        for sample in mono {
            s0 = Double(sample) + coeff * s1 - s2
            s2 = s1
            s1 = s0
        }
        let real = s1 - s2 * cos(omega)
        let imag = s2 * sin(omega)
        return 2.0 * hypot(real, imag) / Double(n)
    }

    private static func fft(_ real: inout [Double], _ imag: inout [Double]) {
        let n = real.count
        var j = 0
        for i in 1..<n {
            var bit = n >> 1
            while j & bit != 0 {
                j ^= bit
                bit >>= 1
            }
            j ^= bit
            if i < j {
                real.swapAt(i, j)
                imag.swapAt(i, j)
            }
        }

        var len = 2
        while len <= n {
            let halfLen = len >> 1
            let angle = -2.0 * Double.pi / Double(len)
            let wLenRe = cos(angle)
            let wLenIm = sin(angle)
            var i = 0
            while i < n {
                var wRe = 1.0
                var wIm = 0.0
                for k in 0..<halfLen {
                    let uRe = real[i + k]
                    let uIm = imag[i + k]
                    let vRe = real[i + k + halfLen] * wRe - imag[i + k + halfLen] * wIm
                    let vIm = real[i + k + halfLen] * wIm + imag[i + k + halfLen] * wRe
                    real[i + k] = uRe + vRe
                    imag[i + k] = uIm + vIm
                    real[i + k + halfLen] = uRe - vRe
                    imag[i + k + halfLen] = uIm - vIm
                    let nextWRe = wRe * wLenRe - wIm * wLenIm
                    wIm = wRe * wLenIm + wIm * wLenRe
                    wRe = nextWRe
                }
                i += len
            }
            len <<= 1
        }
    }
}
