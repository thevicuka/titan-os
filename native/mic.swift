// titan-mic: echo-cancelled microphone -> raw 16 kHz mono int16 PCM on stdout.
// Uses macOS voice processing (the FaceTime echo canceller), so Titan's own speech is
// removed from the mic signal and the user can interrupt it by talking over it.
import AVFoundation
import Foundation

let engine = AVAudioEngine()
let input = engine.inputNode
do { try input.setVoiceProcessingEnabled(true) } catch {
    FileHandle.standardError.write("voice processing unavailable: \(error)\n".data(using: .utf8)!)
    exit(2)
}
if #available(macOS 14.0, *) {
    // do not duck other audio (Titan's own voice must stay at full volume)
    input.voiceProcessingOtherAudioDuckingConfiguration =
        AVAudioVoiceProcessingOtherAudioDuckingConfiguration(enableAdvancedDucking: false, duckingLevel: .min)
}
let inFmt = input.outputFormat(forBus: 0)
let outFmt = AVAudioFormat(commonFormat: .pcmFormatInt16, sampleRate: 16000, channels: 1, interleaved: true)!
// voice processing delivers many channels (audio on ch 0): take ch 0 explicitly, then resample
let monoFmt = AVAudioFormat(commonFormat: .pcmFormatFloat32, sampleRate: inFmt.sampleRate, channels: 1, interleaved: false)!
guard let conv = AVAudioConverter(from: monoFmt, to: outFmt) else {
    FileHandle.standardError.write("no converter from \(inFmt)\n".data(using: .utf8)!)
    exit(3)
}
FileHandle.standardError.write("capturing: \(inFmt)\n".data(using: .utf8)!)
input.installTap(onBus: 0, bufferSize: 1024, format: inFmt) { buf, _ in
    guard let mono = AVAudioPCMBuffer(pcmFormat: monoFmt, frameCapacity: buf.frameLength),
          let src = buf.floatChannelData else { return }
    mono.frameLength = buf.frameLength
    memcpy(mono.floatChannelData![0], src[0], Int(buf.frameLength) * MemoryLayout<Float>.size)
    let cap = AVAudioFrameCount(Double(buf.frameLength) * 16000.0 / inFmt.sampleRate) + 32
    guard let out = AVAudioPCMBuffer(pcmFormat: outFmt, frameCapacity: cap) else { return }
    var fed = false
    var err: NSError?
    conv.convert(to: out, error: &err) { _, status in
        if fed { status.pointee = .noDataNow; return nil }
        fed = true
        status.pointee = .haveData
        return mono
    }
    let n = Int(out.frameLength)
    if n > 0, let p = out.int16ChannelData?[0] {
        FileHandle.standardOutput.write(Data(bytes: p, count: n * 2))
    }
}
do { try engine.start() } catch {
    FileHandle.standardError.write("engine start failed: \(error)\n".data(using: .utf8)!)
    exit(4)
}
signal(SIGPIPE, SIG_DFL)
RunLoop.main.run()
