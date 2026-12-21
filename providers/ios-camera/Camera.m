#import <AVFoundation/AVFoundation.h>
#import <TargetConditionals.h>
#import <objc/runtime.h>

#import "AudioSample.h"
#import "FrameSource.h"
#import "LiveSource.h"
#import "PreviewLayer.h"

#if !TARGET_OS_SIMULATOR || !TARGET_OS_IOS
#error AppLoopCamera is only available on iOS Simulator
#endif

static NSString *const deviceID = @"dev.apploop.camera.replay";
static NSString *const microphoneID = @"dev.apploop.audio.replay";

@class ALCameraDevice, ALCameraInput;
static ALCameraDevice *cameraDevice, *microphoneDevice;
static ALCameraInput *cameraInput, *microphoneInput;

@interface ALCameraDevice : AVCaptureDevice
@end
@implementation ALCameraDevice
- (NSString *)uniqueID { return self == microphoneDevice ? microphoneID : deviceID; }
- (NSString *)localizedName { return self == microphoneDevice ? @"AppLoop PCM Source" : @"AppLoop Replay Camera"; }
- (AVCaptureDevicePosition)position { return self == microphoneDevice ? AVCaptureDevicePositionUnspecified : AVCaptureDevicePositionBack; }
- (AVCaptureDeviceType)deviceType { return self == microphoneDevice ? AVCaptureDeviceTypeMicrophone : AVCaptureDeviceTypeBuiltInWideAngleCamera; }
- (BOOL)isConnected { return YES; }
- (BOOL)isVirtualDevice { return YES; }
- (BOOL)hasMediaType:(AVMediaType)type { return [type isEqual:self == microphoneDevice ? AVMediaTypeAudio : AVMediaTypeVideo]; }
@end

@interface ALCameraInput : AVCaptureDeviceInput
@end
@interface ALCameraDiscovery : AVCaptureDeviceDiscoverySession
@property(nonatomic, copy) NSArray<AVCaptureDevice *> *devices;
@end
@implementation ALCameraDiscovery
@synthesize devices = _devices;
@end

// These test doubles expose only the methods used by the replay path. They
// never enter AVFoundation's native capture graph or open a hardware device.
static ALCameraDiscovery *cameraDiscovery, *microphoneDiscovery, *emptyDiscovery;

@implementation ALCameraInput
- (AVCaptureDevice *)device { return self == microphoneInput ? microphoneDevice : cameraDevice; }
- (NSArray<AVCaptureInputPort *> *)ports { return @[]; }
@end

static BOOL supportsCamera(AVCaptureDevicePosition position) {
    return position == AVCaptureDevicePositionBack || position == AVCaptureDevicePositionUnspecified;
}

@implementation AVCaptureDevice (AppLoopCamera)
+ (AVCaptureDevice *)al_defaultDeviceWithMediaType:(AVMediaType)type {
    if (microphoneDevice && [type isEqual:AVMediaTypeAudio]) {
        return microphoneDevice;
    }
    return cameraDevice && [type isEqual:AVMediaTypeVideo] ? cameraDevice : [self al_defaultDeviceWithMediaType:type];
}
+ (AVCaptureDevice *)al_defaultDeviceWithDeviceType:(AVCaptureDeviceType)deviceType
                                       mediaType:(AVMediaType)mediaType
                                        position:(AVCaptureDevicePosition)position {
    if (microphoneDevice && ([mediaType isEqual:AVMediaTypeAudio] ||
        (!mediaType && [deviceType isEqual:AVCaptureDeviceTypeMicrophone]))) {
        return [deviceType isEqual:AVCaptureDeviceTypeMicrophone] && position == AVCaptureDevicePositionUnspecified
            ? microphoneDevice : nil;
    }
    if (cameraDevice && ([mediaType isEqual:AVMediaTypeVideo] ||
        (!mediaType && [deviceType isEqual:AVCaptureDeviceTypeBuiltInWideAngleCamera]))) {
        return supportsCamera(position) && [deviceType isEqual:AVCaptureDeviceTypeBuiltInWideAngleCamera]
            ? cameraDevice : nil;
    }
    return [self al_defaultDeviceWithDeviceType:deviceType mediaType:mediaType position:position];
}
+ (NSArray<AVCaptureDevice *> *)al_devicesWithMediaType:(AVMediaType)type {
    if (microphoneDevice && [type isEqual:AVMediaTypeAudio]) {
        return @[microphoneDevice];
    }
    return cameraDevice && [type isEqual:AVMediaTypeVideo] ? @[cameraDevice] : [self al_devicesWithMediaType:type];
}
+ (AVCaptureDevice *)al_deviceWithUniqueID:(NSString *)uniqueID {
    if (microphoneDevice && [uniqueID isEqual:microphoneID]) {
        return microphoneDevice;
    }
    return cameraDevice && [uniqueID isEqual:deviceID] ? cameraDevice : [self al_deviceWithUniqueID:uniqueID];
}
@end

@implementation AVCaptureDeviceDiscoverySession (AppLoopCamera)
+ (instancetype)al_discoverySessionWithDeviceTypes:(NSArray<AVCaptureDeviceType> *)types
                                        mediaType:(AVMediaType)type
                                         position:(AVCaptureDevicePosition)position {
    BOOL containsMicrophone = [types containsObject:AVCaptureDeviceTypeMicrophone];
    if (microphoneDevice && ([type isEqual:AVMediaTypeAudio] || (!type && containsMicrophone))) {
        return containsMicrophone && position == AVCaptureDevicePositionUnspecified ? microphoneDiscovery : emptyDiscovery;
    }
    BOOL containsCamera = [types containsObject:AVCaptureDeviceTypeBuiltInWideAngleCamera];
    if (cameraDevice && ([type isEqual:AVMediaTypeVideo] || (!type && containsCamera))) {
        return containsCamera && supportsCamera(position) ? cameraDiscovery : emptyDiscovery;
    }
    return [self al_discoverySessionWithDeviceTypes:types mediaType:type position:position];
}
@end

@implementation AVCaptureDeviceInput (AppLoopCamera)
+ (instancetype)al_deviceInputWithDevice:(AVCaptureDevice *)device error:(NSError **)error {
    if (microphoneDevice && device == microphoneDevice) {
        return microphoneInput;
    }
    return cameraDevice && device == cameraDevice ? cameraInput : [self al_deviceInputWithDevice:device error:error];
}
- (instancetype)al_initWithDevice:(AVCaptureDevice *)device error:(NSError **)error
    __attribute__((objc_method_family(init))) {
    if (microphoneDevice && device == microphoneDevice) {
        return microphoneInput;
    }
    return cameraDevice && device == cameraDevice ? cameraInput : [self al_initWithDevice:device error:error];
}
@end

@interface ALCameraConnection : AVCaptureConnection
@property(nonatomic, weak) AVCaptureSession *owner;
@property(nonatomic, weak) AVCaptureOutput *output;
@property(nonatomic, getter=isEnabled) BOOL enabled;
@end
@implementation ALCameraConnection
@synthesize output = _output, enabled = _enabled;
- (BOOL)isActive { return self.enabled && self.owner && self.output; }
- (NSArray<AVCaptureInputPort *> *)inputPorts { return @[]; }
@end

@interface ALCameraSession : NSObject
@property(nonatomic, weak) AVCaptureSession *owner;
@property(nonatomic) BOOL attached, running;
@property(nonatomic, strong) AVCaptureInput *input;
@property(nonatomic, strong) AVCaptureOutput *output;
@property(nonatomic, strong) ALCameraConnection *connection;
@end
@implementation ALCameraSession
@end

@interface ALCaptureGraph : NSObject
@property(nonatomic) BOOL running, configuringNative;
@property(nonatomic, strong) ALCameraSession *video, *audio;
- (NSArray<ALCameraSession *> *)streams;
@end
@implementation ALCaptureGraph
- (NSArray<ALCameraSession *> *)streams {
    if (self.video && self.audio) {
        return @[self.video, self.audio];
    }
    ALCameraSession *stream = self.video ?: self.audio;
    return stream ? @[stream] : @[];
}
@end

static char sessionKey, connectionKey;
static __weak ALCameraSession *videoSession, *audioSession;
static NSObject *activeSessionLock;

static ALCaptureGraph *virtualSession(AVCaptureSession *session) {
    return objc_getAssociatedObject(session, &sessionKey);
}

static ALCameraConnection *virtualBinding(AVCaptureOutput *output) {
    ALCameraConnection *connection = objc_getAssociatedObject(output, &connectionKey);
    return connection.owner ? connection : nil;
}

@implementation AVCaptureOutput (AppLoopCamera)
- (NSArray<AVCaptureConnection *> *)al_connections {
    ALCameraConnection *connection = virtualBinding(self);
    if (connection) {
        return connection.output ? @[connection] : @[];
    }
    return [self al_connections];
}
@end

@implementation AVCaptureVideoDataOutput (AppLoopCamera)
- (AVCaptureConnection *)al_connectionWithMediaType:(AVMediaType)type {
    ALCameraConnection *connection = virtualBinding(self);
    if (connection) {
        return connection.output && [type isEqual:AVMediaTypeVideo] ? connection : nil;
    }
    return [self al_connectionWithMediaType:type];
}
@end

@implementation AVCaptureAudioDataOutput (AppLoopCamera)
- (AVCaptureConnection *)al_connectionWithMediaType:(AVMediaType)type {
    ALCameraConnection *connection = virtualBinding(self);
    if (connection) {
        return connection.output && [type isEqual:AVMediaTypeAudio] ? connection : nil;
    }
    return [self al_connectionWithMediaType:type];
}
@end

static BOOL virtualInput(AVCaptureInput *input) {
    return input && (input == cameraInput || input == microphoneInput);
}

static ALCameraSession *streamForOutput(ALCaptureGraph *graph, AVCaptureOutput *output) {
    if ([output isKindOfClass:AVCaptureVideoDataOutput.class]) {
        return graph.video;
    }
    if ([output isKindOfClass:AVCaptureAudioDataOutput.class]) {
        return graph.audio;
    }
    return nil;
}

static BOOL canBindOutput(ALCameraSession *stream, AVCaptureOutput *output) {
    return stream && !stream.output && !virtualBinding(output) && output.connections.count == 0;
}

static void connectOutput(ALCameraSession *stream) {
    ALCameraConnection *connection = class_createInstance(ALCameraConnection.class, 0);
    connection.owner = stream.owner;
    connection.output = stream.attached ? stream.output : nil;
    connection.enabled = YES;
    stream.connection = connection;
    objc_setAssociatedObject(stream.output, &connectionKey, connection, OBJC_ASSOCIATION_RETAIN);
}

static void activateStream(ALCameraSession *stream) {
    @synchronized (activeSessionLock) {
        if (stream.input == microphoneInput) {
            audioSession = stream;
        } else {
            videoSession = stream;
        }
    }
}

@implementation AVCaptureSession (AppLoopCamera)
- (void)al_nativeConfiguration:(BOOL)begin {
    @synchronized (self) {
        virtualSession(self).configuringNative = YES;
    }
    @try {
        if (begin) {
            [self al_beginConfiguration];
        } else {
            [self al_commitConfiguration];
        }
    } @finally {
        @synchronized (self) {
            virtualSession(self).configuringNative = NO;
        }
    }
}
- (void)al_beginConfiguration {
    [self al_nativeConfiguration:YES];
}
- (void)al_commitConfiguration {
    [self al_nativeConfiguration:NO];
}
- (BOOL)al_canAddInput:(AVCaptureInput *)input {
    @synchronized (self) {
        ALCaptureGraph *graph = virtualSession(self);
        if (virtualInput(input)) {
            if (graph) {
                ALCameraSession *stream = input == microphoneInput ? graph.audio : graph.video;
                return !stream.attached;
            }
            return [self al_inputs].count == 0 && [self al_outputs].count == 0 && ![self al_isRunning];
        }
        if (graph) {
            return NO;
        }
    }
    return [self al_canAddInput:input];
}
- (void)al_addInput:(AVCaptureInput *)input {
    @synchronized (self) {
        ALCaptureGraph *graph = virtualSession(self);
        if (virtualInput(input)) {
            if (![self canAddInput:input]) {
                return;
            }
            if (!graph) {
                ALPreparePreviewSessionForVirtualInput(self);
                graph = [ALCaptureGraph new];
                objc_setAssociatedObject(self, &sessionKey, graph, OBJC_ASSOCIATION_RETAIN);
            }
            BOOL audio = input == microphoneInput;
            ALCameraSession *stream = audio ? graph.audio : graph.video;
            if (!stream) {
                stream = [ALCameraSession new];
                stream.owner = self;
                stream.input = input;
                if (audio) {
                    graph.audio = stream;
                } else {
                    graph.video = stream;
                }
            }
            @synchronized (stream) {
                stream.attached = YES;
                stream.running = graph.running;
                if (stream.output) {
                    connectOutput(stream);
                }
            }
            if (graph.running) {
                activateStream(stream);
            }
            return;
        }
        if (graph) {
            return;
        }
    }
    [self al_addInput:input];
}
- (void)al_removeInput:(AVCaptureInput *)input {
    @synchronized (self) {
        ALCaptureGraph *graph = virtualSession(self);
        if (graph) {
            ALCameraSession *stream = input == microphoneInput ? graph.audio : graph.video;
            @synchronized (stream) {
                if (stream.input == input) {
                    stream.attached = NO;
                    // The output stays in this session even when it has no connection.
                    stream.connection.output = nil;
                }
            }
            return;
        }
    }
    if (!virtualInput(input)) {
        [self al_removeInput:input];
    }
}
- (NSArray<AVCaptureInput *> *)al_inputs {
    @synchronized (self) {
        ALCaptureGraph *graph = virtualSession(self);
        if (graph && !graph.configuringNative) {
            NSMutableArray *inputs = [NSMutableArray arrayWithCapacity:2];
            for (ALCameraSession *stream in graph.streams) {
                if (stream.attached) {
                    [inputs addObject:stream.input];
                }
            }
            return [inputs copy];
        }
    }
    return [self al_inputs];
}
- (BOOL)al_canAddOutput:(AVCaptureOutput *)output {
    @synchronized (self) {
        ALCaptureGraph *graph = virtualSession(self);
        if (graph) {
            return canBindOutput(streamForOutput(graph, output), output);
        }
    }
    return !virtualBinding(output) && [self al_canAddOutput:output];
}
- (void)al_addOutput:(AVCaptureOutput *)output {
    @synchronized (self) {
        ALCaptureGraph *graph = virtualSession(self);
        if (graph) {
            @synchronized (output) {
                ALCameraSession *stream = streamForOutput(graph, output);
                if (canBindOutput(stream, output)) {
                    @synchronized (stream) {
                        stream.output = output;
                        connectOutput(stream);
                    }
                }
            }
            return;
        }
    }
    if (!virtualBinding(output)) {
        [self al_addOutput:output];
    }
}
- (void)al_removeOutput:(AVCaptureOutput *)output {
    @synchronized (self) {
        ALCaptureGraph *graph = virtualSession(self);
        if (graph) {
            ALCameraSession *stream = streamForOutput(graph, output);
            @synchronized (output) {
                @synchronized (stream) {
                    if (output && stream.output == output) {
                        stream.connection.output = nil;
                        objc_setAssociatedObject(output, &connectionKey, nil, OBJC_ASSOCIATION_RETAIN);
                        stream.output = nil;
                        stream.connection = nil;
                    }
                }
            }
            return;
        }
    }
    if (!virtualBinding(output)) {
        [self al_removeOutput:output];
    }
}
- (NSArray<AVCaptureOutput *> *)al_outputs {
    @synchronized (self) {
        ALCaptureGraph *graph = virtualSession(self);
        if (graph && !graph.configuringNative) {
            NSMutableArray *outputs = [NSMutableArray arrayWithCapacity:2];
            for (ALCameraSession *stream in graph.streams) {
                if (stream.output) {
                    [outputs addObject:stream.output];
                }
            }
            return [outputs copy];
        }
    }
    return [self al_outputs];
}
- (NSArray<AVCaptureConnection *> *)al_connections {
    @synchronized (self) {
        ALCaptureGraph *graph = virtualSession(self);
        if (graph && !graph.configuringNative) {
            NSMutableArray *connections = [NSMutableArray arrayWithCapacity:2];
            for (ALCameraSession *stream in graph.streams) {
                if (stream.attached && stream.connection) {
                    [connections addObject:stream.connection];
                }
            }
            return [connections copy];
        }
    }
    return [self al_connections];
}
- (BOOL)al_isRunning {
    @synchronized (self) {
        ALCaptureGraph *graph = virtualSession(self);
        if (graph && !graph.configuringNative) {
            return graph.running;
        }
    }
    return [self al_isRunning];
}
- (void)al_startRunning {
    @synchronized (self) {
        ALCaptureGraph *graph = virtualSession(self);
        if (graph) {
            graph.running = YES;
            for (ALCameraSession *stream in graph.streams) {
                @synchronized (stream) {
                    stream.running = YES;
                }
                activateStream(stream);
            }
            return;
        }
    }
    [self al_startRunning];
}
- (void)al_stopRunning {
    @synchronized (self) {
        ALCaptureGraph *graph = virtualSession(self);
        if (graph) {
            graph.running = NO;
            for (ALCameraSession *stream in graph.streams) {
                @synchronized (stream) {
                    stream.running = NO;
                }
            }
            return;
        }
    }
    [self al_stopRunning];
}
@end

static CMSampleBufferRef sampleFromFrame(NSData *frame) CF_RETURNS_RETAINED {
    CVPixelBufferRef pixels = NULL;
    if (CVPixelBufferCreate(kCFAllocatorDefault, ALFrameWidth, ALFrameHeight,
                            kCVPixelFormatType_32BGRA, NULL, &pixels) != kCVReturnSuccess) {
        return NULL;
    }
    if (CVPixelBufferLockBaseAddress(pixels, 0) != kCVReturnSuccess) {
        CFRelease(pixels);
        return NULL;
    }
    uint8_t *destination = CVPixelBufferGetBaseAddress(pixels);
    const uint8_t *source = frame.bytes;
    size_t stride = CVPixelBufferGetBytesPerRow(pixels);
    for (size_t row = 0; row < ALFrameHeight; row++) {
        memcpy(destination + row * stride, source + row * ALFrameWidth * 4, ALFrameWidth * 4);
    }
    CVPixelBufferUnlockBaseAddress(pixels, 0);

    CMVideoFormatDescriptionRef description = NULL;
    CMSampleBufferRef sample = NULL;
    CMSampleTimingInfo timing = {kCMTimeInvalid, CMClockGetTime(CMClockGetHostTimeClock()), kCMTimeInvalid};
    if (CMVideoFormatDescriptionCreateForImageBuffer(kCFAllocatorDefault, pixels, &description) == noErr) {
        CMSampleBufferCreateReadyWithImageBuffer(kCFAllocatorDefault, pixels, description, &timing, &sample);
        CFRelease(description);
    }
    CFRelease(pixels);
    return sample;
}

static SEL delegateSelector(void) {
    return @selector(captureOutput:didOutputSampleBuffer:fromConnection:);
}

@protocol ALSampleOutput <NSObject>
@property(nonatomic, readonly) id sampleBufferDelegate;
@property(nonatomic, readonly) dispatch_queue_t sampleBufferCallbackQueue;
@end

@interface ALReplayPump : NSObject
- (instancetype)initWithDocuments:(NSString *)documents audio:(BOOL)audio liveSource:(ALLiveSource *)source;
@end

@implementation ALReplayPump {
    BOOL _audio;
    dispatch_source_t timer;
    dispatch_queue_t pumpQueue;
    dispatch_source_t wakeup;
    ALFrameSource *frameSource;
    ALLiveSource *liveSource;
    NSString *statusPath;
    NSDictionary *lastStatus;
    NSTimeInterval lastStatusWrite;
    NSUInteger delivered;
    BOOL inFlight, wasStarted, previewOnly, previewPending;
    NSString *deliveryError;

}

- (instancetype)initWithDocuments:(NSString *)documents audio:(BOOL)audio liveSource:(ALLiveSource *)source {
    if ((self = [super init])) {
        _audio = audio;
        NSString *filename = audio ? @"apploop-audio.json" : @"apploop-camera.json";
        statusPath = [documents stringByAppendingPathComponent:filename];
        liveSource = source;
        if (!liveSource) {
            frameSource = [[ALFrameSource alloc] initWithDocuments:documents audio:audio];
        }
        pumpQueue = dispatch_queue_create("dev.apploop.media.replay", DISPATCH_QUEUE_SERIAL);
        timer = dispatch_source_create(DISPATCH_SOURCE_TYPE_TIMER, 0, 0, pumpQueue);
        __weak ALReplayPump *weakSelf = self;
        dispatch_source_set_event_handler(timer, ^{ @autoreleasepool { [weakSelf pump]; } });
        // Live audio may arrive in bursts. A timer with a 20 ms period has no
        // spare capacity to catch up after a single delayed delegate call.
        if (liveSource) {
            wakeup = dispatch_source_create(DISPATCH_SOURCE_TYPE_DATA_ADD, 0, 0, pumpQueue);
            dispatch_source_set_event_handler(wakeup, ^{ @autoreleasepool { [weakSelf pump]; } });
            dispatch_resume(wakeup);
            [liveSource setWakeup:wakeup forAudio:_audio];
        }
        uint64_t period = liveSource ? 100 : (audio ? 20 : 66);
        dispatch_source_set_timer(timer, DISPATCH_TIME_NOW, period * NSEC_PER_MSEC, 5 * NSEC_PER_MSEC);
        dispatch_resume(timer);
    }
    return self;
}

- (void)reportReady:(BOOL)ready state:(NSString *)state error:(NSString *)error {
    ALLiveCounts counts = {.received = delivered, .delivered = delivered};
    NSString *streamError = nil;
    NSString *streamState = [liveSource stateForAudio:_audio counts:&counts error:&streamError];
    if (!state) {
        state = streamState ?: frameSource.state;
        error = streamError ?: frameSource.error ?: error;
    }
    NSDictionary *status = @{
        @"ready": @(ready),
        @"connection": @(counts.connection),
        @"delivered": @(counts.delivered),
        @"received": @(counts.received),
        @"dropped": @(counts.dropped),
        @"queueDropped": @(counts.queueDropped),
        @"disconnectDropped": @(counts.disconnectDropped),
        @"deliveryDropped": @(counts.deliveryDropped),
        @"error": error ?: NSNull.null,
        @"state": state,
        @"deliveryLayer": _audio ? @"AVCaptureAudioDataOutputDelegate" :
            (previewOnly ? @"AVCaptureVideoPreviewLayer" : @"AVCaptureVideoDataOutputDelegate"),
    };
    if ([status isEqualToDictionary:lastStatus]) return;
    NSTimeInterval time = NSProcessInfo.processInfo.systemUptime;
    // Keep readiness and generation changes prompt, but coalesce counters so
    // filesystem latency does not hold up every 20 ms audio delegate callback.
    if (liveSource && _audio && time - lastStatusWrite < 0.1 &&
        [status[@"ready"] isEqual:lastStatus[@"ready"]] &&
        [status[@"connection"] isEqual:lastStatus[@"connection"]] &&
        [status[@"state"] isEqual:lastStatus[@"state"]] &&
        [status[@"error"] isEqual:lastStatus[@"error"]]) {
        return;
    }
    NSData *json = [NSJSONSerialization dataWithJSONObject:status options:0 error:NULL];
    if ([json writeToFile:statusPath atomically:YES]) {
        lastStatus = status;
        lastStatusWrite = time;
    }
}

- (BOOL)presentFrame:(NSData *)frame stream:(ALCameraSession *)state generation:(NSUInteger)generation {
    @synchronized (activeSessionLock) {
        if (videoSession != state) return NO;
    }
    AVCaptureSession *owner;
    @synchronized (state) {
        owner = state.running && state.attached ? state.owner : nil;
    }
    if (!owner || (liveSource && ![liveSource isCurrentGeneration:generation])) return NO;
    return ALPresentPreviewFrame(owner, frame);
}

- (void)pump {
    ALCameraSession *state;
    @synchronized (activeSessionLock) {
        state = _audio ? audioSession : videoSession;
    }
    AVCaptureOutput<ALSampleOutput> *output;
    ALCameraConnection *connection;
    BOOL running;
    @synchronized (state) {
        running = state.owner && state.running;
        output = state.attached ? (AVCaptureOutput<ALSampleOutput> *)state.output : nil;
        connection = state.connection;
    }
    if (!running) {
        [self reportReady:NO state:wasStarted ? @"stopped" : @"waiting_for_session" error:nil];
        return;
    }
    wasStarted = YES;
    id<AVCaptureVideoDataOutputSampleBufferDelegate, AVCaptureAudioDataOutputSampleBufferDelegate> delegate = output.sampleBufferDelegate;
    dispatch_queue_t callbackQueue = output.sampleBufferCallbackQueue;
    NSNumber *format = _audio ? nil : ((AVCaptureVideoDataOutput *)output).videoSettings[(NSString *)kCVPixelBufferPixelFormatTypeKey];
    BOOL supported = !format || format.unsignedIntValue == kCVPixelFormatType_32BGRA;
    BOOL subscribed = supported && callbackQueue && connection.enabled && [delegate respondsToSelector:delegateSelector()];
    BOOL hasLayer = !_audio && state.attached && ALHasPreviewLayer(state.owner);
    previewOnly = !subscribed && hasLayer;
    if (!subscribed && !hasLayer) {
        [self reportReady:NO state:supported ? @"not_subscribed" : @"unsupported_format"
                    error:supported ? @"not_subscribed" : @"expected_bgra"];
        return;
    }
    if (inFlight) {
        [self reportReady:YES state:nil error:deliveryError];
        return;
    }

    NSUInteger generation = 0;
    NSData *frame = liveSource ? [liveSource takeFrameForAudio:_audio generation:&generation]
                               : [frameSource nextFrame];
    if (frame) {
        // A preview-only subscription acknowledges the presentation itself. With
        // both consumers, the delegate is authoritative and the UI can skip frames.
        BOOL layerOnly = previewOnly;
        id retainedSample = nil;
        if (layerOnly) {
            callbackQueue = dispatch_get_main_queue();
        } else {
            retainedSample = CFBridgingRelease(_audio ? ALAudioSampleFromPCM(frame) : sampleFromFrame(frame));
        }
        if (!layerOnly && !retainedSample) {
            [frameSource rewindFrame];
            [liveSource recordDeliveryForAudio:_audio generation:generation sent:NO];
            [self reportReady:YES state:@"delivery_error" error:@"sample_creation_failed"];
            return;
        }
        if (hasLayer && !layerOnly && !previewPending) {
            previewPending = YES;
            dispatch_async(dispatch_get_main_queue(), ^{
                [self presentFrame:frame stream:state generation:generation];
                dispatch_async(self->pumpQueue, ^{ self->previewPending = NO; });
            });
        }
        inFlight = YES;
        dispatch_async(callbackQueue, ^{
            BOOL active;
            @synchronized (activeSessionLock) {
                active = (self->_audio ? audioSession : videoSession) == state;
            }
            @synchronized (state) {
                active = active && state.owner && state.running && state.attached &&
                         state.connection == connection;
            }
            BOOL sent = active && connection.enabled && output.sampleBufferDelegate == delegate &&
                        output.sampleBufferCallbackQueue == callbackQueue;
            BOOL current = !self->liveSource || [self->liveSource isCurrentGeneration:generation];
            sent = sent && current;
            if (layerOnly) {
                sent = active && current && [self presentFrame:frame stream:state generation:generation];
            } else if (sent) {
                [delegate captureOutput:output didOutputSampleBuffer:(__bridge CMSampleBufferRef)retainedSample
                                        fromConnection:connection];
            }
            dispatch_async(self->pumpQueue, ^{
                [self->liveSource recordDeliveryForAudio:self->_audio generation:generation sent:sent];
                if (sent) {
                    if (!self->liveSource) {
                        self->delivered++;
                    }
                    self->deliveryError = nil;
                } else {
                    [self->frameSource rewindFrame];
                    self->deliveryError = current ? @"subscription_changed" : nil;
                }
                self->inFlight = NO;
                // A coalesced wakeup may already have fired during this call.
                // Deliver the next queued packet only after this delegate returned.
                if (self->liveSource && sent) {
                    [self pump];
                }
            });
        });
    }
    [self reportReady:YES state:nil error:deliveryError];
}

@end

static ALReplayPump *videoPump, *audioPump;

static void exchange(Class cls, BOOL classMethod, SEL original, SEL replacement) {
    Class methodClass = classMethod ? object_getClass(cls) : cls;
    Method old = class_getInstanceMethod(methodClass, original);
    Method new = class_getInstanceMethod(methodClass, replacement);
    if (class_addMethod(methodClass, original, method_getImplementation(new), method_getTypeEncoding(new))) {
        class_replaceMethod(methodClass, replacement, method_getImplementation(old), method_getTypeEncoding(old));
    } else {
        method_exchangeImplementations(old, new);
    }
}

#define CLASS_HOOK(cls, original, replacement) exchange(cls.class, YES, @selector(original), @selector(replacement))
#define SESSION_HOOK(original, replacement) exchange(AVCaptureSession.class, NO, @selector(original), @selector(replacement))

__attribute__((constructor)) static void installCamera(void) {
    @autoreleasepool {
        NSDictionary<NSString *, NSString *> *env = NSProcessInfo.processInfo.environment;
        NSString *actual = NSBundle.mainBundle.bundleIdentifier;
        NSString *expected = env[@"APPLOOP_TARGET_BUNDLE"] ?: @"dev.apploop.scanlogin";
        BOOL video = [env[@"APPLOOP_CAMERA"] isEqual:@"1"];
        BOOL audio = [env[@"APPLOOP_AUDIO"] isEqual:@"1"];
        if ((!video && !audio) || ![expected isEqual:actual] ||
            [actual.lowercaseString hasPrefix:@"com.apple."]) {
            return;
        }

        if (video) {
            ALInstallPreviewLayers();
            cameraDevice = class_createInstance(ALCameraDevice.class, 0);
            cameraInput = class_createInstance(ALCameraInput.class, 0);
            cameraDiscovery = class_createInstance(ALCameraDiscovery.class, 0);
            cameraDiscovery.devices = @[cameraDevice];
        }
        if (audio) {
            microphoneDevice = class_createInstance(ALCameraDevice.class, 0);
            microphoneInput = class_createInstance(ALCameraInput.class, 0);
            microphoneDiscovery = class_createInstance(ALCameraDiscovery.class, 0);
            microphoneDiscovery.devices = @[microphoneDevice];
        }
        emptyDiscovery = class_createInstance(ALCameraDiscovery.class, 0);
        emptyDiscovery.devices = @[];
        activeSessionLock = [NSObject new];

        CLASS_HOOK(AVCaptureDevice, defaultDeviceWithMediaType:, al_defaultDeviceWithMediaType:);
        CLASS_HOOK(AVCaptureDevice, defaultDeviceWithDeviceType:mediaType:position:, al_defaultDeviceWithDeviceType:mediaType:position:);
        CLASS_HOOK(AVCaptureDevice, devicesWithMediaType:, al_devicesWithMediaType:);
        CLASS_HOOK(AVCaptureDevice, deviceWithUniqueID:, al_deviceWithUniqueID:);
        CLASS_HOOK(AVCaptureDeviceDiscoverySession, discoverySessionWithDeviceTypes:mediaType:position:,
                   al_discoverySessionWithDeviceTypes:mediaType:position:);
        CLASS_HOOK(AVCaptureDeviceInput, deviceInputWithDevice:error:, al_deviceInputWithDevice:error:);
        exchange(AVCaptureDeviceInput.class, NO, @selector(initWithDevice:error:), @selector(al_initWithDevice:error:));
        SESSION_HOOK(beginConfiguration, al_beginConfiguration);
        SESSION_HOOK(commitConfiguration, al_commitConfiguration);
        SESSION_HOOK(canAddInput:, al_canAddInput:);
        SESSION_HOOK(addInput:, al_addInput:);
        SESSION_HOOK(removeInput:, al_removeInput:);
        SESSION_HOOK(inputs, al_inputs);
        SESSION_HOOK(connections, al_connections);
        exchange(AVCaptureOutput.class, NO, @selector(connections), @selector(al_connections));
        if (video) {
            exchange(AVCaptureVideoDataOutput.class, NO, @selector(connectionWithMediaType:), @selector(al_connectionWithMediaType:));
        }
        if (audio) {
            exchange(AVCaptureAudioDataOutput.class, NO, @selector(connectionWithMediaType:), @selector(al_connectionWithMediaType:));
        }
        SESSION_HOOK(canAddOutput:, al_canAddOutput:);
        SESSION_HOOK(addOutput:, al_addOutput:);
        SESSION_HOOK(removeOutput:, al_removeOutput:);
        SESSION_HOOK(outputs, al_outputs);
        SESSION_HOOK(isRunning, al_isRunning);
        SESSION_HOOK(startRunning, al_startRunning);
        SESSION_HOOK(stopRunning, al_stopRunning);

        NSString *documents = NSSearchPathForDirectoriesInDomains(NSDocumentDirectory, NSUserDomainMask, YES).firstObject;
        [NSFileManager.defaultManager createDirectoryAtPath:documents withIntermediateDirectories:YES attributes:nil error:NULL];
        NSString *port = env[@"APPLOOP_STREAM_PORT"];
        NSString *token = env[@"APPLOOP_STREAM_TOKEN"];
        ALLiveSource *source = port || token ? [[ALLiveSource alloc] initWithPort:port token:token] : nil;
        if (video) {
            videoPump = [[ALReplayPump alloc] initWithDocuments:documents audio:NO liveSource:source];
        }
        if (audio) {
            audioPump = [[ALReplayPump alloc] initWithDocuments:documents audio:YES liveSource:source];
        }
    }
}
