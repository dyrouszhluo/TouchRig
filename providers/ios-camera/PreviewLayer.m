#import "PreviewLayer.h"

#import <CoreGraphics/CoreGraphics.h>
#import <QuartzCore/QuartzCore.h>
#import <objc/runtime.h>

#import "FrameSource.h"

@interface ALPreviewRegistry : NSObject
@property(nonatomic, readonly) NSHashTable<AVCaptureVideoPreviewLayer *> *layers;
@property(nonatomic, getter=isVirtual) BOOL virtual;
@end

@implementation ALPreviewRegistry
- (instancetype)init {
    if ((self = [super init])) {
        _layers = [[NSHashTable alloc] initWithOptions:NSPointerFunctionsWeakMemory |
                                                      NSPointerFunctionsObjectPointerPersonality
                                            capacity:0];
    }
    return self;
}
@end

@interface ALPreviewAttachment : NSObject
@property(nonatomic, strong) AVCaptureSession *session;
@property(atomic, getter=isVirtual) BOOL virtual;
// Access only on the main thread.
@property(nonatomic, strong) CALayer *overlay;
@end

@implementation ALPreviewAttachment
@end

static char registryKey, attachmentKey;
static NSObject *previewLock;

static ALPreviewRegistry *registryForSession(AVCaptureSession *session, BOOL create) {
    ALPreviewRegistry *registry = objc_getAssociatedObject(session, &registryKey);
    if (session && !registry && create) {
        registry = [ALPreviewRegistry new];
        objc_setAssociatedObject(session, &registryKey, registry, OBJC_ASSOCIATION_RETAIN);
    }
    return registry;
}

static ALPreviewAttachment *attachmentForLayer(AVCaptureVideoPreviewLayer *layer) {
    return objc_getAssociatedObject(layer, &attachmentKey);
}

static void removeOverlay(ALPreviewAttachment *attachment) {
    [attachment.overlay removeFromSuperlayer];
    attachment.overlay.contents = nil;
    attachment.overlay = nil;
}

static void trackSession(AVCaptureVideoPreviewLayer *layer, AVCaptureSession *session) {
    ALPreviewAttachment *old = attachmentForLayer(layer);
    if (!layer || old.session == session) {
        return;
    }
    [registryForSession(old.session, NO).layers removeObject:layer];
    ALPreviewAttachment *attachment = nil;
    if (session) {
        ALPreviewRegistry *registry = registryForSession(session, YES);
        attachment = [ALPreviewAttachment new];
        attachment.session = session;
        attachment.virtual = registry.isVirtual;
        [registry.layers addObject:layer];
    }
    objc_setAssociatedObject(layer, &attachmentKey, attachment, OBJC_ASSOCIATION_RETAIN);
    if (old.isVirtual) {
        if (NSThread.isMainThread) {
            removeOverlay(old);
        } else {
            dispatch_async(dispatch_get_main_queue(), ^{ removeOverlay(old); });
        }
    }
}

static void layoutOverlay(AVCaptureVideoPreviewLayer *layer, CALayer *overlay) {
    if (!overlay) {
        return;
    }
    AVLayerVideoGravity gravity = layer.videoGravity;
    CALayerContentsGravity contentsGravity = kCAGravityResizeAspect;
    if ([gravity isEqualToString:AVLayerVideoGravityResize]) {
        contentsGravity = kCAGravityResize;
    } else if ([gravity isEqualToString:AVLayerVideoGravityResizeAspectFill]) {
        contentsGravity = kCAGravityResizeAspectFill;
    }
    [CATransaction begin];
    [CATransaction setDisableActions:YES];
    overlay.frame = layer.bounds;
    overlay.contentsGravity = contentsGravity;
    [CATransaction commit];
}

@implementation AVCaptureVideoPreviewLayer (AppLoopPreview)
+ (instancetype)al_layerWithSession:(AVCaptureSession *)session {
    @synchronized (previewLock) {
        if (registryForSession(session, NO).isVirtual) {
            return [[self alloc] initWithSession:session];
        }
        AVCaptureVideoPreviewLayer *layer = [self al_layerWithSession:session];
        trackSession(layer, session);
        return layer;
    }
}

- (instancetype)al_initWithSession:(AVCaptureSession *)session __attribute__((objc_method_family(init))) {
    @synchronized (previewLock) {
        self = registryForSession(session, NO).isVirtual ? [self init] : [self al_initWithSession:session];
        trackSession(self, session);
        return self;
    }
}

- (AVCaptureSession *)al_previewSession {
    ALPreviewAttachment *attachment = attachmentForLayer(self);
    return attachment.isVirtual ? attachment.session : [self al_previewSession];
}

- (void)al_setPreviewSession:(AVCaptureSession *)session {
    @synchronized (previewLock) {
        ALPreviewAttachment *old = attachmentForLayer(self);
        if (!registryForSession(session, NO).isVirtual) {
            if (old.isVirtual) {
                // The native setter must see its own detached session through the getter.
                old.virtual = NO;
                @try {
                    if (session) {
                        [self al_setPreviewSession:session];
                    }
                } @finally {
                    old.virtual = YES;
                }
            } else {
                [self al_setPreviewSession:session];
            }
        } else if (!old.isVirtual && [self al_previewSession]) {
            [self al_setPreviewSession:nil];
        }
        trackSession(self, session);
    }
}

- (void)al_previewLayoutSublayers {
    [self al_previewLayoutSublayers];
    if (NSThread.isMainThread) {
        layoutOverlay(self, attachmentForLayer(self).overlay);
    }
}

- (void)al_setPreviewBounds:(CGRect)bounds {
    [self al_setPreviewBounds:bounds];
    if (NSThread.isMainThread) {
        layoutOverlay(self, attachmentForLayer(self).overlay);
    }
}

- (void)al_setPreviewVideoGravity:(AVLayerVideoGravity)gravity {
    [self al_setPreviewVideoGravity:gravity];
    if (NSThread.isMainThread) {
        layoutOverlay(self, attachmentForLayer(self).overlay);
    }
}
@end

static void hook(Class cls, SEL original, SEL replacement) {
    Method old = class_getInstanceMethod(cls, original);
    Method new = class_getInstanceMethod(cls, replacement);
    if (class_addMethod(cls, original, method_getImplementation(new), method_getTypeEncoding(new))) {
        class_replaceMethod(cls, replacement, method_getImplementation(old), method_getTypeEncoding(old));
    } else {
        method_exchangeImplementations(old, new);
    }
}

void ALInstallPreviewLayers(void) {
    static dispatch_once_t once;
    dispatch_once(&once, ^{
        previewLock = [NSObject new];
        Class cls = AVCaptureVideoPreviewLayer.class;
        hook(object_getClass(cls), @selector(layerWithSession:), @selector(al_layerWithSession:));
        hook(cls, @selector(initWithSession:), @selector(al_initWithSession:));
        hook(cls, @selector(session), @selector(al_previewSession));
        hook(cls, @selector(setSession:), @selector(al_setPreviewSession:));
        hook(cls, @selector(layoutSublayers), @selector(al_previewLayoutSublayers));
        hook(cls, @selector(setBounds:), @selector(al_setPreviewBounds:));
        hook(cls, @selector(setVideoGravity:), @selector(al_setPreviewVideoGravity:));
    });
}

void ALPreparePreviewSessionForVirtualInput(AVCaptureSession *session) {
    if (!previewLock || !session) {
        return;
    }
    @synchronized (previewLock) {
        ALPreviewRegistry *registry = registryForSession(session, YES);
        if (registry.isVirtual) {
            return;
        }
        registry.virtual = YES;
        for (AVCaptureVideoPreviewLayer *layer in registry.layers.allObjects) {
            [layer al_setPreviewSession:nil];
            attachmentForLayer(layer).virtual = YES;
        }
    }
}

BOOL ALHasPreviewLayer(AVCaptureSession *session) {
    @synchronized (previewLock) {
        return registryForSession(session, NO).layers.anyObject != nil;
    }
}

BOOL ALPresentPreviewFrame(AVCaptureSession *session, NSData *bgra) {
    if (!NSThread.isMainThread || bgra.length != ALFrameBytes || !ALHasPreviewLayer(session)) {
        return NO;
    }
    CGDataProviderRef provider = CGDataProviderCreateWithCFData((__bridge CFDataRef)bgra);
    if (!provider) {
        return NO;
    }
    CGColorSpaceRef color = CGColorSpaceCreateDeviceRGB();
    // Camera frames are opaque. BGRA stores the unused alpha byte last.
    CGImageRef image = CGImageCreate(ALFrameWidth, ALFrameHeight, 8, 32, ALFrameWidth * 4, color,
                                    kCGBitmapByteOrder32Little | kCGImageAlphaNoneSkipFirst, provider,
                                    NULL, false, kCGRenderingIntentDefault);
    CGColorSpaceRelease(color);
    CGDataProviderRelease(provider);
    if (!image) {
        return NO;
    }
    BOOL presented = NO;
    @synchronized (previewLock) {
        for (AVCaptureVideoPreviewLayer *layer in registryForSession(session, NO).layers.allObjects) {
            ALPreviewAttachment *attachment = attachmentForLayer(layer);
            if (!attachment.isVirtual || attachment.session != session) {
                continue;
            }
            [CATransaction begin];
            [CATransaction setDisableActions:YES];
            if (!attachment.overlay) {
                attachment.overlay = [CALayer layer];
                [layer addSublayer:attachment.overlay];
            }
            layoutOverlay(layer, attachment.overlay);
            attachment.overlay.contents = (__bridge id)image;
            [CATransaction commit];
            presented = YES;
        }
    }
    CGImageRelease(image);
    return presented;
}
