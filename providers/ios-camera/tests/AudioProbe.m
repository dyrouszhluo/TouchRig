#import <AVFoundation/AVFoundation.h>
#import <UIKit/UIKit.h>

@interface ALAudioProbeScene : UIResponder <UIWindowSceneDelegate>
@property(nonatomic, strong) UIWindow *window;
@end

@implementation ALAudioProbeScene
- (void)scene:(UIScene *)scene willConnectToSession:(UISceneSession *)session
      options:(UISceneConnectionOptions *)options {
    (void)session;
    (void)options;
    self.window = [[UIWindow alloc] initWithWindowScene:(UIWindowScene *)scene];
    self.window.rootViewController = [UIViewController new];
    self.window.rootViewController.view.backgroundColor = UIColor.systemBackgroundColor;
    [self.window makeKeyAndVisible];
}
@end

static void writeReport(NSString *filename, NSDictionary *report) {
    NSString *documents = NSSearchPathForDirectoriesInDomains(NSDocumentDirectory, NSUserDomainMask, YES).firstObject;
    NSData *json = [NSJSONSerialization dataWithJSONObject:report options:0 error:NULL];
    [json writeToFile:[documents stringByAppendingPathComponent:filename] atomically:YES];
}

@interface ALAudioProbe : UIResponder
    <UIApplicationDelegate, AVCaptureAudioDataOutputSampleBufferDelegate, AVCaptureVideoDataOutputSampleBufferDelegate>
@end

@implementation ALAudioProbe {
    NSMutableArray<AVCaptureSession *> *_sessions;
    dispatch_queue_t _samples;
    NSUInteger _received, _videoReceived;
    BOOL _privateMedia;
}

- (BOOL)application:(UIApplication *)application didFinishLaunchingWithOptions:(NSDictionary *)options {
    (void)application;
    (void)options;
    dispatch_async(dispatch_get_global_queue(QOS_CLASS_USER_INITIATED, 0), ^{
        self->_samples = dispatch_queue_create("dev.apploop.media.probe", DISPATCH_QUEUE_SERIAL);
        self->_sessions = [NSMutableArray new];
        NSDictionary<NSString *, NSString *> *env = NSProcessInfo.processInfo.environment;
        self->_privateMedia = [env[@"APPLOOP_PRIVATE_MEDIA"] isEqual:@"1"];
        if ([env[@"APPLOOP_AUDIO"] isEqual:@"1"]) {
            [self startSource:AVMediaTypeAudio deviceID:@"dev.apploop.audio.replay"];
        }
        if ([env[@"APPLOOP_CAMERA"] isEqual:@"1"]) {
            [self startSource:AVMediaTypeVideo deviceID:@"dev.apploop.camera.replay"];
        }
    });
    return YES;
}

- (void)startSource:(AVMediaType)type deviceID:(NSString *)deviceID {
    AVCaptureDevice *device = [AVCaptureDevice defaultDeviceWithMediaType:type];
    if ([type isEqual:AVMediaTypeVideo]) {
        AVCaptureDeviceDiscoverySession *discovery = [AVCaptureDeviceDiscoverySession
            discoverySessionWithDeviceTypes:@[AVCaptureDeviceTypeBuiltInWideAngleCamera]
            mediaType:type position:AVCaptureDevicePositionBack];
        if (discovery.devices.firstObject != device) {
            return;
        }
    }
    // The probe never configures an input from a real device.
    if (![device.uniqueID isEqual:deviceID]) {
        return;
    }
    AVCaptureDeviceInput *input = [AVCaptureDeviceInput deviceInputWithDevice:device error:NULL];
    AVCaptureSession *session = [AVCaptureSession new];
    [session beginConfiguration];
    if (input && [session canAddInput:input]) {
        [session addInput:input];
        AVCaptureOutput *output;
        if ([type isEqual:AVMediaTypeAudio]) {
            AVCaptureAudioDataOutput *audio = [AVCaptureAudioDataOutput new];
            [audio setSampleBufferDelegate:self queue:_samples];
            output = audio;
        } else {
            AVCaptureVideoDataOutput *video = [AVCaptureVideoDataOutput new];
            video.videoSettings = @{(NSString *)kCVPixelBufferPixelFormatTypeKey: @(kCVPixelFormatType_32BGRA)};
            [video setSampleBufferDelegate:self queue:_samples];
            output = video;
        }
        if ([session canAddOutput:output]) {
            [session addOutput:output];
        }
    }
    [session commitConfiguration];
    [_sessions addObject:session];
    [session startRunning];
}

- (void)videoSample:(CMSampleBufferRef)sample {
    CVPixelBufferRef pixels = CMSampleBufferGetImageBuffer(sample);
    if (!pixels || CVPixelBufferGetWidth(pixels) != 640 || CVPixelBufferGetHeight(pixels) != 480 ||
        CVPixelBufferGetPixelFormatType(pixels) != kCVPixelFormatType_32BGRA) {
        return;
    }
    if (_privateMedia) {
        writeReport(@"apploop-camera-probe.json", @{
            @"received": @(++_videoReceived), @"width": @640, @"height": @480,
        });
        return;
    }
    if (CVPixelBufferLockBaseAddress(pixels, kCVPixelBufferLock_ReadOnly) != kCVReturnSuccess) {
        return;
    }
    const uint8_t *bytes = CVPixelBufferGetBaseAddress(pixels);
    uint8_t blue = bytes[0];
    uint8_t green = bytes[1];
    uint8_t red = bytes[2];
    uint8_t alpha = bytes[3];
    CVPixelBufferUnlockBaseAddress(pixels, kCVPixelBufferLock_ReadOnly);
    writeReport(@"apploop-camera-probe.json", @{
        @"received": @(++_videoReceived),
        @"width": @640, @"height": @480,
        @"firstPixelBGRA": @[@(blue), @(green), @(red), @(alpha)],
    });
}

- (void)captureOutput:(AVCaptureOutput *)output didOutputSampleBuffer:(CMSampleBufferRef)sample
       fromConnection:(AVCaptureConnection *)connection {
    dispatch_assert_queue(_samples);
    if (connection.output != output) {
        return;
    }
    if ([output isKindOfClass:AVCaptureVideoDataOutput.class]) {
        [self videoSample:sample];
        return;
    }
    CMAudioFormatDescriptionRef format = CMSampleBufferGetFormatDescription(sample);
    const AudioStreamBasicDescription *spec = CMAudioFormatDescriptionGetStreamBasicDescription(format);
    if (!spec || spec->mSampleRate != 16000 || spec->mChannelsPerFrame != 1 || spec->mBitsPerChannel != 16) {
        return;
    }
    CMBlockBufferRef block = CMSampleBufferGetDataBuffer(sample);
    NSUInteger sampleCount = CMSampleBufferGetNumSamples(sample);
    if (!block || !sampleCount || sampleCount > 16000 ||
        CMBlockBufferGetDataLength(block) != sampleCount * sizeof(int16_t)) {
        return;
    }
    if (_privateMedia) {
        writeReport(@"apploop-audio-probe.json", @{
            @"received": @(++_received), @"sampleRate": @(spec->mSampleRate), @"samples": @(sampleCount),
        });
        return;
    }
    NSMutableData *pcm = [NSMutableData dataWithLength:sampleCount * sizeof(int16_t)];
    if (CMBlockBufferCopyDataBytes(block, 0, pcm.length, pcm.mutableBytes) != noErr) {
        return;
    }
    const int16_t *samples = pcm.bytes;
    NSUInteger ascendingCrossings = 0;
    for (NSUInteger i = 1; i < sampleCount; i++) {
        if (samples[i - 1] <= 0 && samples[i] > 0) {
            ascendingCrossings++;
        }
    }

    NSDictionary *report = @{
        @"received": @(++_received),
        @"sampleRate": @(spec->mSampleRate),
        @"samples": @(sampleCount),
        @"toneHz": @(ascendingCrossings * spec->mSampleRate / sampleCount),
    };
    writeReport(@"apploop-audio-probe.json", report);
}
@end

int main(int argc, char *argv[]) {
    @autoreleasepool {
        return UIApplicationMain(argc, argv, nil, NSStringFromClass(ALAudioProbe.class));
    }
}
