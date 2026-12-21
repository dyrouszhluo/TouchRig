#import "AudioSample.h"

CMSampleBufferRef ALAudioSampleFromPCM(NSData *pcm) {
    static const size_t sampleSize = sizeof(int16_t);
    if (!pcm.length || pcm.length % sampleSize != 0 || pcm.length > 32000) {
        return NULL;
    }

    const AudioStreamBasicDescription spec = {
        .mSampleRate = 16000,
        .mFormatID = kAudioFormatLinearPCM,
        .mFormatFlags = kAudioFormatFlagIsSignedInteger | kAudioFormatFlagIsPacked,
        .mBytesPerPacket = sampleSize,
        .mFramesPerPacket = 1,
        .mBytesPerFrame = sampleSize,
        .mChannelsPerFrame = 1,
        .mBitsPerChannel = 16,
    };
    CMAudioFormatDescriptionRef format = NULL;
    if (CMAudioFormatDescriptionCreate(kCFAllocatorDefault, &spec, 0, NULL, 0, NULL, NULL, &format) != noErr) {
        return NULL;
    }

    CMBlockBufferRef block = NULL;
    CMSampleBufferRef sample = NULL;
    if (CMBlockBufferCreateWithMemoryBlock(kCFAllocatorDefault, NULL, pcm.length, kCFAllocatorDefault,
                                           NULL, 0, pcm.length, kCMBlockBufferAssureMemoryNowFlag, &block) == noErr) {
        if (CMBlockBufferReplaceDataBytes(pcm.bytes, block, 0, pcm.length) == noErr) {
            CMAudioSampleBufferCreateReadyWithPacketDescriptions(
                kCFAllocatorDefault, block, format, pcm.length / sampleSize,
                CMClockGetTime(CMClockGetHostTimeClock()), NULL, &sample);
        }
        CFRelease(block);
    }
    CFRelease(format);
    return sample;
}
