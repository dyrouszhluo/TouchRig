#import <AVFoundation/AVFoundation.h>
#import <UIKit/UIKit.h>
#import <QuartzCore/QuartzCore.h>

static CGRect previewFrame(void) {
    return CGRectMake(16, 110, 288, 216);
}

static void writeReport(NSString *path, NSDictionary *report) {
    NSData *json = [NSJSONSerialization dataWithJSONObject:report options:0 error:NULL];
    [json writeToFile:path atomically:YES];
}

@interface ALCaptureProbeScene : UIResponder
    <UIWindowSceneDelegate, AVCaptureVideoDataOutputSampleBufferDelegate, AVCaptureAudioDataOutputSampleBufferDelegate>
@property(nonatomic, strong) UIWindow *window;
@end

@implementation ALCaptureProbeScene {
    AVCaptureSession *_captureSession;
    AVCaptureVideoPreviewLayer *_preview;
    AVCaptureVideoDataOutput *_video;
    AVCaptureAudioDataOutput *_audio;
    AVCaptureConnection *_videoConnection, *_audioConnection;
    dispatch_queue_t _samples;
    NSString *_reportPath, *_commandPath, *_phase;
    NSUInteger _videoCount, _audioCount, _invalidSamples, _previewChanges;
    NSDictionary *_videoFormat, *_audioFormat;
    uint64_t _previousPreview;
    BOOL _havePreviousPreview;
}

- (void)scene:(UIScene *)scene willConnectToSession:(UISceneSession *)sceneSession
      options:(UISceneConnectionOptions *)options {
    (void)sceneSession;
    (void)options;
    self.window = [[UIWindow alloc] initWithWindowScene:(UIWindowScene *)scene];
    self.window.rootViewController = [UIViewController new];
    self.window.rootViewController.view.backgroundColor = UIColor.blackColor;
    [self.window makeKeyAndVisible];

    NSString *documents = NSSearchPathForDirectoriesInDomains(NSDocumentDirectory, NSUserDomainMask, YES).firstObject;
    _reportPath = [documents stringByAppendingPathComponent:@"capture-probe.json"];
    _commandPath = [documents stringByAppendingPathComponent:@"capture-command.txt"];
    dispatch_async(dispatch_get_main_queue(), ^{ [self configure]; });
}

- (void)fail:(NSString *)message {
    writeReport(_reportPath, @{@"error": message});
}

- (void)configure {
    AVCaptureDevice *camera = [AVCaptureDevice defaultDeviceWithMediaType:AVMediaTypeVideo];
    AVCaptureDevice *microphone = [AVCaptureDevice defaultDeviceWithMediaType:AVMediaTypeAudio];
    if (![camera.uniqueID isEqual:@"dev.apploop.camera.replay"] ||
        ![microphone.uniqueID isEqual:@"dev.apploop.audio.replay"]) {
        [self fail:@"virtual camera and microphone were not found"];
        return;
    }
    AVCaptureDeviceInput *cameraInput = [AVCaptureDeviceInput deviceInputWithDevice:camera error:NULL];
    AVCaptureDeviceInput *microphoneInput = [AVCaptureDeviceInput deviceInputWithDevice:microphone error:NULL];
    if (!cameraInput || !microphoneInput) {
        [self fail:@"could not make both virtual inputs"];
        return;
    }

    _samples = dispatch_queue_create("dev.apploop.capture-probe.samples", DISPATCH_QUEUE_SERIAL);
    _video = [AVCaptureVideoDataOutput new];
    _video.videoSettings = @{(NSString *)kCVPixelBufferPixelFormatTypeKey: @(kCVPixelFormatType_32BGRA)};
    [_video setSampleBufferDelegate:self queue:_samples];
    _audio = [AVCaptureAudioDataOutput new];
    [_audio setSampleBufferDelegate:self queue:_samples];

    _captureSession = [AVCaptureSession new];
    // Most camera view controllers attach the layer before configuring inputs.
    _preview = [AVCaptureVideoPreviewLayer layerWithSession:_captureSession];
    [_captureSession beginConfiguration];
    for (AVCaptureInput *input in @[cameraInput, microphoneInput]) {
        if ([_captureSession canAddInput:input]) {
            [_captureSession addInput:input];
        }
    }
    for (AVCaptureOutput *output in @[_video, _audio]) {
        if ([_captureSession canAddOutput:output]) {
            [_captureSession addOutput:output];
        }
    }
    [_captureSession commitConfiguration];
    if (_captureSession.inputs.count != 2 || _captureSession.outputs.count != 2 ||
        ![_captureSession.inputs containsObject:cameraInput] ||
        ![_captureSession.inputs containsObject:microphoneInput] ||
        ![_captureSession.outputs containsObject:_video] ||
        ![_captureSession.outputs containsObject:_audio]) {
        [self fail:@"one session did not retain both virtual inputs and outputs"];
        return;
    }

    _videoConnection = [_video connectionWithMediaType:AVMediaTypeVideo];
    _audioConnection = [_audio connectionWithMediaType:AVMediaTypeAudio];
    if (!_videoConnection || !_audioConnection || _videoConnection == _audioConnection ||
        _videoConnection.output != _video || _audioConnection.output != _audio ||
        ![_captureSession.connections containsObject:_videoConnection] ||
        ![_captureSession.connections containsObject:_audioConnection] ||
        !_videoConnection.enabled || !_audioConnection.enabled) {
        [self fail:@"separate video and audio output connections were not configured"];
        return;
    }
    _videoConnection.enabled = NO;
    BOOL audioUnaffected = !_videoConnection.enabled && _audioConnection.enabled;
    _videoConnection.enabled = YES;
    _audioConnection.enabled = NO;
    BOOL videoUnaffected = !_audioConnection.enabled && _videoConnection.enabled;
    _audioConnection.enabled = YES;
    if (!audioUnaffected || !videoUnaffected || !_audioConnection.enabled) {
        [self fail:@"output connection enablement was not independent"];
        return;
    }

    _preview.videoGravity = AVLayerVideoGravityResizeAspectFill;
    _preview.frame = previewFrame();
    _preview.backgroundColor = UIColor.blackColor.CGColor;
    [self.window.rootViewController.view.layer addSublayer:_preview];
    if (![self previewIsAttached]) {
        [self fail:@"preview was not attached to the capture session and view"];
        return;
    }
    [_captureSession startRunning];
    if (!_captureSession.running) {
        [self fail:@"combined session did not start"];
        return;
    }
    _phase = @"combined";
    [self tick];
}

- (BOOL)previewIsAttached {
    return _preview.session == _captureSession &&
           [_preview.videoGravity isEqual:AVLayerVideoGravityResizeAspectFill] &&
           CGRectEqualToRect(_preview.frame, previewFrame()) &&
           _preview.superlayer == self.window.rootViewController.view.layer &&
           !self.window.hidden && !_preview.hidden && _preview.opacity > 0;
}

- (NSUInteger)samplePreview {
    enum { width = 48, height = 36, bytesPerPixel = 4 };
    uint8_t pixels[width * height * bytesPerPixel] = {0};
    CGColorSpaceRef color = CGColorSpaceCreateDeviceRGB();
    CGContextRef context = CGBitmapContextCreate(pixels, width, height, 8, width * bytesPerPixel,
                                                color, kCGImageAlphaPremultipliedLast | kCGBitmapByteOrder32Big);
    CGColorSpaceRelease(color);
    if (!context) {
        return 0;
    }
    CGContextScaleCTM(context, width / CGRectGetWidth(_preview.bounds), height / CGRectGetHeight(_preview.bounds));
    [_preview renderInContext:context];
    CGContextRelease(context);

    NSUInteger colored = 0;
    uint64_t signature = 14695981039346656037ULL;
    for (size_t i = 0; i < sizeof(pixels); i += bytesPerPixel) {
        uint8_t r = pixels[i], g = pixels[i + 1], b = pixels[i + 2];
        if (MAX(r, MAX(g, b)) - MIN(r, MIN(g, b)) > 28) {
            colored++;
        }
        signature = (signature ^ r) * 1099511628211ULL;
        signature = (signature ^ g) * 1099511628211ULL;
        signature = (signature ^ b) * 1099511628211ULL;
    }
    // Synthetic video contains moving color bars across most of the preview.
    // Report only color coverage and the count of changes between successive frames.
    if (colored >= width * height / 4) {
        if (_havePreviousPreview && _previousPreview != signature) {
            _previewChanges++;
        }
        _previousPreview = signature;
        _havePreviousPreview = YES;
    }
    return colored;
}

- (void)tick {
    NSString *command = [NSString stringWithContentsOfFile:_commandPath encoding:NSUTF8StringEncoding error:NULL];
    if ([_phase isEqual:@"combined"] && [command isEqual:@"stop"]) {
        [_captureSession stopRunning];
        if (_captureSession.running) {
            [self fail:@"combined session did not stop"];
            return;
        }
        _phase = @"stopped";
    } else if ([_phase isEqual:@"stopped"] && [command isEqual:@"restart"]) {
        [_captureSession beginConfiguration];
        [_captureSession removeOutput:_video];
        [_captureSession commitConfiguration];
        if (_captureSession.inputs.count != 2 || _captureSession.outputs.count != 1 ||
            ![_captureSession.outputs containsObject:_audio] ||
            [_captureSession.connections containsObject:_videoConnection]) {
            [self fail:@"video output was not removed while audio remained configured"];
            return;
        }
        _preview.session = nil;
        if (_preview.session || [self samplePreview] != 0) {
            [self fail:@"detached preview retained a session or old pixels"];
            return;
        }
        _preview.session = _captureSession;
        _previewChanges = 0;
        _havePreviousPreview = NO;
        [_captureSession startRunning];
        if (!_captureSession.running) {
            [self fail:@"session did not restart after removing the video data output"];
            return;
        }
        _phase = @"previewOnly";
    }
    if (![self previewIsAttached]) {
        [self fail:@"preview lost its session or layer attachment"];
        return;
    }

    NSUInteger colored = [self samplePreview];
    __block NSDictionary *stats;
    dispatch_sync(_samples, ^{
        stats = @{
            @"videoCallbacks": @(self->_videoCount), @"audioCallbacks": @(self->_audioCount),
            @"invalidSamples": @(self->_invalidSamples),
            @"videoFormat": self->_videoFormat ?: NSNull.null, @"audioFormat": self->_audioFormat ?: NSNull.null,
        };
    });
    NSMutableDictionary *report = [stats mutableCopy];
    [report addEntriesFromDictionary:@{
        @"phase": _phase, @"running": @(_captureSession.running),
        @"previewColoredPixels": @(colored), @"previewChanges": @(_previewChanges),
        @"dataOutputs": @(_captureSession.outputs.count),
    }];
    writeReport(_reportPath, report);
    dispatch_after(dispatch_time(DISPATCH_TIME_NOW, 100 * NSEC_PER_MSEC), dispatch_get_main_queue(), ^{ [self tick]; });
}

- (void)captureOutput:(AVCaptureOutput *)output didOutputSampleBuffer:(CMSampleBufferRef)sample
       fromConnection:(AVCaptureConnection *)connection {
    dispatch_assert_queue(_samples);
    if (output == _video) {
        _videoCount++;
        CVPixelBufferRef pixels = CMSampleBufferGetImageBuffer(sample);
        if (connection == _videoConnection && connection.output == output && CMSampleBufferDataIsReady(sample) &&
            pixels && CVPixelBufferGetPixelFormatType(pixels) == kCVPixelFormatType_32BGRA &&
            CVPixelBufferGetWidth(pixels) == 640 && CVPixelBufferGetHeight(pixels) == 480) {
            _videoFormat = @{@"width": @640, @"height": @480, @"pixelFormat": @"BGRA"};
            return;
        }
    } else if (output == _audio) {
        _audioCount++;
        CMAudioFormatDescriptionRef format = CMSampleBufferGetFormatDescription(sample);
        const AudioStreamBasicDescription *spec = format ? CMAudioFormatDescriptionGetStreamBasicDescription(format) : NULL;
        CMBlockBufferRef block = CMSampleBufferGetDataBuffer(sample);
        CMItemCount samples = CMSampleBufferGetNumSamples(sample);
        if (connection == [_audio connectionWithMediaType:AVMediaTypeAudio] &&
            connection.output == output && CMSampleBufferDataIsReady(sample) &&
            spec && spec->mFormatID == kAudioFormatLinearPCM && spec->mSampleRate == 16000 &&
            spec->mChannelsPerFrame == 1 && spec->mBitsPerChannel == 16 &&
            (spec->mFormatFlags & kAudioFormatFlagIsSignedInteger) &&
            (spec->mFormatFlags & kAudioFormatFlagIsPacked) &&
            !(spec->mFormatFlags & (kAudioFormatFlagIsBigEndian | kAudioFormatFlagIsFloat)) &&
            block && samples > 0 && samples <= 16000 &&
            CMBlockBufferGetDataLength(block) == (size_t)samples * sizeof(int16_t)) {
            _audioFormat = @{@"sampleRate": @16000, @"channels": @1, @"bitsPerChannel": @16, @"format": @"PCM"};
            return;
        }
    }
    _invalidSamples++;
}
@end

@interface ALCaptureProbeApp : UIResponder <UIApplicationDelegate>
@end

@implementation ALCaptureProbeApp
@end

int main(int argc, char *argv[]) {
    @autoreleasepool {
        return UIApplicationMain(argc, argv, nil, NSStringFromClass(ALCaptureProbeApp.class));
    }
}
