#import "../AudioSample.h"
#import "../FrameSource.h"
#import <assert.h>

static void put(NSString *directory, NSString *file, NSData *bytes) {
    assert([bytes writeToFile:[directory stringByAppendingPathComponent:file] atomically:YES]);
}

int main(int argc, const char *argv[]) {
    @autoreleasepool {
        assert(argc == 2);
        NSString *directory = @(argv[1]);
        ALFrameSource *source = [[ALFrameSource alloc] initWithDocuments:directory audio:NO];
        NSMutableData *first = [NSMutableData dataWithLength:ALFrameBytes];
        NSMutableData *second = [NSMutableData dataWithLength:ALFrameBytes];
        memset(second.mutableBytes, 127, second.length);

        assert(![source nextFrame]);
        assert([source.state isEqual:@"waiting_for_play"]);
        put(directory, @"apploop-camera.play", NSData.data);
        assert(![source nextFrame]);
        assert([source.error isEqual:@"replay_missing"]);

        put(directory, @"apploop-camera.bgra", [NSData dataWithBytes:"1" length:1]);
        assert(![source nextFrame]);
        assert([source.error isEqual:@"invalid_frame_length"]);
        NSMutableData *tape = [first mutableCopy];
        [tape appendData:second];
        put(directory, @"apploop-camera.bgra", tape);
        assert([[source nextFrame] isEqual:first]);
        [source rewindFrame];
        assert([[source nextFrame] isEqual:first]);
        assert([[source nextFrame] isEqual:second]);
        assert(![source nextFrame]);
        assert([source.state isEqual:@"replay_complete"] && !source.error);

        // Replacing the play marker starts the tape again.
        put(directory, @"apploop-camera.play", NSData.data);
        assert([[source nextFrame] isEqual:first]);

        put(directory, @"apploop-camera.play", [@"live\n" dataUsingEncoding:NSUTF8StringEncoding]);
        assert(![source nextFrame]);
        assert([source.state isEqual:@"waiting_for_frames"] && !source.error);
        put(directory, @"apploop-live.bgra", first);
        assert([[source nextFrame] isEqual:first]);
        assert(![source nextFrame]);
        assert([source.state isEqual:@"live"] && !source.error);
        put(directory, @"apploop-live.bgra", second);
        assert([[source nextFrame] isEqual:second]);
        [NSThread sleepForTimeInterval:2.05];
        assert(![source nextFrame]);
        assert([source.error isEqual:@"stream_stalled"]);
        put(directory, @"apploop-live.bgra", first);
        assert([[source nextFrame] isEqual:first]);
        assert(!source.error);

        ALFrameSource *audio = [[ALFrameSource alloc] initWithDocuments:directory audio:YES];
        assert(![audio nextFrame] && [audio.state isEqual:@"waiting_for_play"]);
        put(directory, @"apploop-audio.play", NSData.data);
        put(directory, @"apploop-live.pcm", [NSData dataWithBytes:"1" length:1]);
        assert(![audio nextFrame] && [audio.error isEqual:@"invalid_pcm_length"]);
        NSData *pcm = [NSData dataWithBytes:"1234" length:4];
        put(directory, @"apploop-live.pcm", pcm);
        assert([[audio nextFrame] isEqual:pcm]);
        assert(![audio nextFrame] && !audio.error);

        CMSampleBufferRef sample = ALAudioSampleFromPCM(pcm);
        assert(sample && CMSampleBufferGetNumSamples(sample) == 2);
        CMAudioFormatDescriptionRef format = CMSampleBufferGetFormatDescription(sample);
        const AudioStreamBasicDescription *spec = CMAudioFormatDescriptionGetStreamBasicDescription(format);
        assert(spec->mSampleRate == 16000 && spec->mChannelsPerFrame == 1 && spec->mBitsPerChannel == 16);
        assert(spec->mFormatFlags == (kAudioFormatFlagIsSignedInteger | kAudioFormatFlagIsPacked));
        char copy[4];
        assert(CMBlockBufferCopyDataBytes(CMSampleBufferGetDataBuffer(sample), 0, sizeof(copy), copy) == noErr);
        assert(memcmp(copy, pcm.bytes, pcm.length) == 0);
        CFRelease(sample);

        puts("PASS video replay, live freshness and recovery, and PCM sample payload");
    }
    return 0;
}
