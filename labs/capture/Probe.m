#import "Adapter.h"
#import <CoreImage/CoreImage.h>
#import <UIKit/UIKit.h>
#import <Vision/Vision.h>
#import <time.h>

static ALCaptureAdapter *probeAdapter;
static char callbackQueueKey;
static uint64_t sequence;

static NSURL *document(NSString *name) {
    NSURL *directory = [NSFileManager.defaultManager URLsForDirectory:NSDocumentDirectory
                                                            inDomains:NSUserDomainMask].firstObject;
    return [directory URLByAppendingPathComponent:name];
}

__attribute__((visibility("default"), used))
void ALDeliver(const unsigned char *bgra, int width, int height) {
    if (width <= 0 || width > INT32_MAX / 4 || height <= 0) {
        return;
    }
    ALFrame frame = {
        .sequence = __atomic_add_fetch(&sequence, 1, __ATOMIC_RELAXED),
        .timestampNanoseconds = clock_gettime_nsec_np(CLOCK_MONOTONIC),
        .width = (size_t)width,
        .height = (size_t)height,
        .rowBytes = (size_t)width * 4,
        .bytes = bgra,
        .byteCount = (size_t)width * 4 * (size_t)height,
    };
    [probeAdapter deliverFrame:frame];
}

@interface Probe : UIResponder <UIApplicationDelegate, AVCaptureVideoDataOutputSampleBufferDelegate>
@property(nonatomic, strong) UIWindow *window;
@end

@implementation Probe {
    AVCaptureVideoDataOutput *_output;
    NSMutableArray<NSString *> *_decoded;
    NSUInteger _callbacks;
    NSUInteger _wrongQueue;
    NSUInteger _visionErrors;
    NSUInteger _logErrors;
}

- (void)captureOutput:(AVCaptureOutput *)output
    didOutputSampleBuffer:(CMSampleBufferRef)sample fromConnection:(AVCaptureConnection *)connection {
    (void)connection;
    _callbacks++;
    if (!dispatch_get_specific(&callbackQueueKey) || output != _output) {
        _wrongQueue++;
        return;
    }

    VNDetectBarcodesRequest *request = [VNDetectBarcodesRequest new];
#pragma clang diagnostic push
#pragma clang diagnostic ignored "-Wdeprecated-declarations"
    request.revision = VNDetectBarcodesRequestRevision1;
    request.usesCPUOnly = YES;
#pragma clang diagnostic pop
    request.symbologies = @[VNBarcodeSymbologyQR];
    VNImageRequestHandler *handler = [[VNImageRequestHandler alloc]
        initWithCVPixelBuffer:CMSampleBufferGetImageBuffer(sample) orientation:kCGImagePropertyOrientationUp options:@{}];
    NSError *failure = nil;
    if (![handler performRequests:@[request] error:&failure]) {
        [failure.description writeToURL:document(@"vision-error.txt") atomically:YES encoding:NSUTF8StringEncoding error:NULL];
        _visionErrors++;
        return;
    }
    for (VNBarcodeObservation *result in request.results) {
        if (result.payloadStringValue) {
            [_decoded addObject:result.payloadStringValue];
        }
    }
    if (request.results.count) {
        NSString *text = [[_decoded componentsJoinedByString:@"\n"] stringByAppendingString:@"\n"];
        if (![text writeToURL:document(@"decoded.txt") atomically:YES encoding:NSUTF8StringEncoding error:NULL]) {
            _logErrors++;
        }
    }
}

- (void)selfTestWithPrepared:(ALInputStatus)prepared started:(ALInputStatus)started {
    const size_t width = 640, height = 480, stride = width * 4;
    NSMutableData *pixels = [NSMutableData dataWithLength:stride * height];
    memset(pixels.mutableBytes, 255, pixels.length);
    NSString *token = NSUUID.UUID.UUIDString;
    CIFilter *generator = [CIFilter filterWithName:@"CIQRCodeGenerator"];
    [generator setValue:[token dataUsingEncoding:NSUTF8StringEncoding] forKey:@"inputMessage"];
    CIImage *qr = [generator.outputImage imageByApplyingTransform:CGAffineTransformMakeScale(8, 8)];
    CGRect extent = qr.extent;
    CGColorSpaceRef colorSpace = CGColorSpaceCreateDeviceRGB();
    CIContext *context = [CIContext contextWithOptions:nil];
    size_t x = (width - (size_t)extent.size.width) / 2;
    size_t y = (height - (size_t)extent.size.height) / 2;
    [context render:qr toBitmap:(uint8_t *)pixels.mutableBytes + y * stride + x * 4 rowBytes:stride
             bounds:extent format:kCIFormatBGRA8 colorSpace:colorSpace];
    CGColorSpaceRelease(colorSpace);

    ALDeliver(pixels.bytes, (int)width, (int)height);
    BOOL matched = _callbacks == 1 && [_decoded isEqualToArray:@[token]];
    memset(pixels.mutableBytes, 255, pixels.length);
    ALDeliver(pixels.bytes, (int)width, (int)height);
    BOOL blank = _callbacks == 2 && _decoded.count == 1;

    ALFrame truncated = {3, 1, width, height, stride, pixels.bytes, pixels.length - 1};
    BOOL rejected = ![probeAdapter deliverFrame:truncated];
    ALInputStatus stopped = [probeAdapter stop];
    ALDeliver(pixels.bytes, (int)width, (int)height);
    BOOL noCallbackAfterStop = !stopped.running && stopped.delivered == 2 && _callbacks == 2;
    NSString *stored = [NSString stringWithContentsOfURL:document(@"decoded.txt") encoding:NSUTF8StringEncoding error:NULL];
    BOOL logMatches = [stored isEqualToString:[token stringByAppendingString:@"\n"]];

    BOOL passed = prepared.subscribed && !prepared.running && started.running && matched && blank &&
        rejected && noCallbackAfterStop && !_wrongQueue && !_visionErrors && !_logErrors && logMatches;
    NSString *report = [NSString stringWithFormat:
        @"%@ layer=%s callbacks=%lu queue_errors=%lu qr_match=%d blank_no_match=%d truncated_rejected=%d stop_no_callback=%d log_match=%d vision_errors=%lu log_errors=%lu camera_present=%d\n",
        passed ? @"PASS" : @"FAIL", stopped.deliveryLayer, (unsigned long)_callbacks, (unsigned long)_wrongQueue,
        matched, blank, rejected, noCallbackAfterStop, logMatches, (unsigned long)_visionErrors, (unsigned long)_logErrors,
        [AVCaptureDevice defaultDeviceWithMediaType:AVMediaTypeVideo] != nil];
    [report writeToURL:document(@"result.txt") atomically:YES encoding:NSUTF8StringEncoding error:NULL];
    [NSFileManager.defaultManager removeItemAtURL:document(@"decoded.txt") error:NULL];
}

- (BOOL)application:(UIApplication *)application didFinishLaunchingWithOptions:(NSDictionary *)options {
    (void)application;
    (void)options;


    _decoded = [NSMutableArray array];
    _output = [AVCaptureVideoDataOutput new];
    _output.videoSettings = @{(id)kCVPixelBufferPixelFormatTypeKey: @(kCVPixelFormatType_32BGRA)};
    dispatch_queue_t queue = dispatch_queue_create("dev.apploop.captureprobe.delegate", DISPATCH_QUEUE_SERIAL);
    dispatch_queue_set_specific(queue, &callbackQueueKey, &callbackQueueKey, NULL);
    [_output setSampleBufferDelegate:self queue:queue];
    probeAdapter = [ALCaptureAdapter new];
    ALInputStatus prepared = [probeAdapter prepare:_output];
    ALInputStatus started = [probeAdapter start];
    if (![NSProcessInfo.processInfo.environment[@"AL_EXTERNAL"] isEqualToString:@"1"] && [NSProcessInfo.processInfo.arguments containsObject:@"--self-test"]) {
        [self selfTestWithPrepared:prepared started:started];
    }
    return YES;
}
@end

int main(int argc, char *argv[]) {
    @autoreleasepool {
        return UIApplicationMain(argc, argv, nil, NSStringFromClass(Probe.class));
    }
}

@interface ProbeScene : UIResponder <UIWindowSceneDelegate>
@property(nonatomic,strong) UIWindow *window;
@end
@implementation ProbeScene
- (void)scene:(UIScene *)scene willConnectToSession:(UISceneSession *)session options:(UISceneConnectionOptions *)options {
    self.window = [[UIWindow alloc] initWithWindowScene:(UIWindowScene *)scene];
    self.window.rootViewController = [UIViewController new];
    [self.window makeKeyAndVisible];
}
@end
