#import <CoreGraphics/CoreGraphics.h>
#import <Foundation/Foundation.h>
#import <Network/Network.h>
#import <UIKit/UIKit.h>
#import <arpa/inet.h>
#import <errno.h>
#import <fcntl.h>
#import <poll.h>
#import <unistd.h>

// A fixed loopback health endpoint owned by this run. Never take a host or
// port from a UI request. A timeout is inconclusive, not proof of an outage.
static NSString *AppLoopEndpointObservation(void) {
    NSInteger port = NSProcessInfo.processInfo.environment[@"APPLOOP_TEST_PORT"].integerValue;
    if (port < 1024 || port > 65535) return @"unknown";
    int fd = socket(AF_INET, SOCK_STREAM, 0);
    if (fd < 0) return @"unknown";
    struct sockaddr_in addr = {.sin_len = sizeof(addr), .sin_family = AF_INET,
                               .sin_port = htons((uint16_t)port),
                               .sin_addr = {.s_addr = htonl(INADDR_LOOPBACK)}};
    int status = -1;
    if (fcntl(fd, F_SETFL, O_NONBLOCK) == 0) {
        status = connect(fd, (struct sockaddr *)&addr, sizeof(addr)) == 0 ? 0 : errno;
        if (status == EINPROGRESS) {
            struct pollfd wait = {.fd = fd, .events = POLLOUT};
            socklen_t size = sizeof(status);
            if (poll(&wait, 1, 1000) <= 0 ||
                getsockopt(fd, SOL_SOCKET, SO_ERROR, &status, &size) != 0) status = -1;
        }
    }
    close(fd);
    return status == 0 ? @"connected" : status == ECONNREFUSED ? @"refused" : @"unknown";
}

static NSString *const kAppLoopUIInputFile = @"apploop-ui.in";
static NSString *const kAppLoopUIOutputFile = @"apploop-ui.out";
static const NSUInteger kAppLoopPreviewLimit = 2 * 1024 * 1024;

static dispatch_data_t AppLoopPreviewData(NSData *bytes) {
    return dispatch_data_create(bytes.bytes, bytes.length, NULL, DISPATCH_DATA_DESTRUCTOR_DEFAULT);
}

static BOOL AppLoopPreviewMatches(dispatch_data_t incoming, NSData *expected) {
    if (incoming == nil || dispatch_data_get_size(incoming) != expected.length) {
        return NO;
    }
    const uint8_t *expectedBytes = expected.bytes;
    __block uint8_t difference = 0;
    dispatch_data_apply(incoming, ^bool(__unused dispatch_data_t region, size_t offset, const void *buffer, size_t size) {
        const uint8_t *bytes = buffer;
        for (size_t index = 0; index < size; index++) {
            difference |= bytes[index] ^ expectedBytes[offset + index];
        }
        return true;
    });
    return difference == 0;
}

@interface AppLoopUIBridge : NSObject
+ (instancetype)sharedBridge;
- (void)start;
@end

@implementation AppLoopUIBridge {
    dispatch_queue_t _pollQueue;
    dispatch_source_t _timer;
    NSString *_lastProcessedId;
    BOOL _processing;
    dispatch_queue_t _previewQueue;
    nw_endpoint_t _previewEndpoint;
    nw_connection_t _previewConnection;
    NSData *_childProof;
    NSData *_hostProof;
}

+ (instancetype)sharedBridge {
    static AppLoopUIBridge *instance = nil;
    static dispatch_once_t onceToken;
    dispatch_once(&onceToken, ^{
        instance = [[AppLoopUIBridge alloc] init];
    });
    return instance;
}

- (instancetype)init {
    self = [super init];
    if (self) {
        _pollQueue = dispatch_queue_create("dev.apploop.ui-bridge", DISPATCH_QUEUE_SERIAL);
        _lastProcessedId = nil;
        _processing = NO;
    }
    return self;
}

- (void)start {
    if (_timer != nil) {
        return;
    }
    _timer = dispatch_source_create(DISPATCH_SOURCE_TYPE_TIMER, 0, 0, _pollQueue);
    dispatch_source_set_timer(_timer,
                              dispatch_time(DISPATCH_TIME_NOW, (int64_t)(100 * NSEC_PER_MSEC)),
                              (uint64_t)(50 * NSEC_PER_MSEC),
                              (uint64_t)(10 * NSEC_PER_MSEC));
    __weak typeof(self) weakSelf = self;
    dispatch_source_set_event_handler(_timer, ^{
        [weakSelf pollOnce];
    });
    dispatch_resume(_timer);
    [self startPreview];
}

#pragma mark - App Preview Transport

- (void)startPreview {
    NSDictionary<NSString *, NSString *> *env = [NSProcessInfo processInfo].environment;
    NSString *port = env[@"APPLOOP_PREVIEW_PORT"];
    NSString *token = env[@"APPLOOP_PREVIEW_TOKEN"];
    NSString *target = env[@"APPLOOP_TARGET_BUNDLE"];
    NSInteger portNumber = port.integerValue;
    NSCharacterSet *nonHex = [NSCharacterSet characterSetWithCharactersInString:@"0123456789abcdef"].invertedSet;
    if (![env[@"APPLOOP_UI"] isEqualToString:@"1"] || target.length == 0 ||
        ![target isEqualToString:[NSBundle mainBundle].bundleIdentifier] ||
        portNumber < 1 || portNumber > 65535 || ![port isEqualToString:@(portNumber).stringValue] ||
        token.length != 128 || [token rangeOfCharacterFromSet:nonHex].location != NSNotFound) {
        return;
    }
    _childProof = [[token substringToIndex:64] dataUsingEncoding:NSASCIIStringEncoding];
    _hostProof = [[token substringFromIndex:64] dataUsingEncoding:NSASCIIStringEncoding];
    _previewEndpoint = nw_endpoint_create_host("127.0.0.1", port.UTF8String);
    _previewQueue = dispatch_queue_create("dev.apploop.ui-preview", DISPATCH_QUEUE_SERIAL);
    dispatch_async(_previewQueue, ^{ [self connectPreview]; });
}

- (void)connectPreview {
    nw_parameters_t parameters = nw_parameters_create_secure_tcp(NW_PARAMETERS_DISABLE_PROTOCOL,
                                                                  NW_PARAMETERS_DEFAULT_CONFIGURATION);
    nw_connection_t connection = nw_connection_create(_previewEndpoint, parameters);
    _previewConnection = connection;
    nw_connection_set_queue(connection, _previewQueue);
    nw_connection_set_state_changed_handler(connection, ^(nw_connection_state_t state, __unused nw_error_t error) {
        if (connection != self->_previewConnection) {
            return;
        }
        if (state == nw_connection_state_ready) {
            [self authenticatePreview:connection];
        } else if (state == nw_connection_state_waiting || state == nw_connection_state_failed) {
            [self reconnectPreview:connection];
        }
    });
    nw_connection_start(connection);
}

- (void)reconnectPreview:(nw_connection_t)connection {
    if (connection != _previewConnection) {
        return;
    }
    _previewConnection = nil;
    nw_connection_set_state_changed_handler(connection, nil);
    nw_connection_cancel(connection);
    dispatch_after(dispatch_time(DISPATCH_TIME_NOW, 250 * NSEC_PER_MSEC), _previewQueue, ^{
        [self connectPreview];
    });
}

- (void)authenticatePreview:(nw_connection_t)connection {
    nw_connection_send(connection, AppLoopPreviewData(_childProof), NW_CONNECTION_DEFAULT_MESSAGE_CONTEXT, true,
                       ^(nw_error_t error) {
        if (error != nil) {
            [self reconnectPreview:connection];
        }
    });
    nw_connection_receive(connection, 64, 64,
                          ^(dispatch_data_t proof, __unused nw_content_context_t context,
                            __unused bool complete, nw_error_t error) {
        if (connection != self->_previewConnection) {
            return;
        }
        if (error != nil || !AppLoopPreviewMatches(proof, self->_hostProof)) {
            [self reconnectPreview:connection];
            return;
        }
        [self receivePreviewRequest:connection];
    });
}

- (void)receivePreviewRequest:(nw_connection_t)connection {
    nw_connection_receive(connection, 1, 1,
                          ^(dispatch_data_t request, __unused nw_content_context_t context,
                            __unused bool complete, nw_error_t error) {
        if (connection != self->_previewConnection) {
            return;
        }
        if (error != nil || !AppLoopPreviewMatches(request, [@"J" dataUsingEncoding:NSASCIIStringEncoding])) {
            [self reconnectPreview:connection];
            return;
        }
        dispatch_time_t deadline = dispatch_time(DISPATCH_TIME_NOW, 750 * NSEC_PER_MSEC);
        dispatch_async(dispatch_get_main_queue(), ^{
            NSData *jpeg = dispatch_time(DISPATCH_TIME_NOW, 0) < deadline ? [self previewJPEG] : nil;
            dispatch_async(self->_previewQueue, ^{
                if (connection == self->_previewConnection) {
                    [self sendPreview:jpeg connection:connection];
                }
            });
        });
    });
}

- (void)sendPreview:(NSData *)jpeg connection:(nw_connection_t)connection {
    NSUInteger size = jpeg.length <= kAppLoopPreviewLimit ? jpeg.length : 0;
    uint32_t networkSize = CFSwapInt32HostToBig((uint32_t)size);
    NSMutableData *frame = [NSMutableData dataWithBytes:&networkSize length:sizeof(networkSize)];
    if (size > 0) {
        [frame appendData:jpeg];
    }
    nw_connection_send(connection, AppLoopPreviewData(frame), NW_CONNECTION_DEFAULT_MESSAGE_CONTEXT, true,
                       ^(nw_error_t error) {
        if (connection != self->_previewConnection) {
            return;
        }
        if (error != nil) {
            [self reconnectPreview:connection];
        } else {
            [self receivePreviewRequest:connection];
        }
    });
}

- (NSData *)previewJPEG {
    if ([UIApplication sharedApplication].applicationState != UIApplicationStateActive) {
        return nil;
    }
    UIWindow *primary = nil;
    for (UIWindow *window in [self visibleWindows]) {
        if (window.rootViewController.viewIfLoaded.window != window ||
            (window.windowScene != nil && window.windowScene.activationState != UISceneActivationStateForegroundActive)) {
            continue;
        }
        if (primary == nil || (!primary.isKeyWindow && window.isKeyWindow)) {
            primary = window;
        }
    }
    if (primary == nil) {
        return nil;
    }
    // A foreground iPad scene can also contain non-content overlay windows.
    // Composite only the app's selected content window in its own coordinates.
    CGRect viewport = primary.bounds;
    if (CGRectIsEmpty(viewport) || CGRectIsInfinite(viewport)) {
        return nil;
    }
    CGFloat scale = MIN(1.0, MIN(1200.0 / viewport.size.width, 850.0 / viewport.size.height));
    CGSize size = CGSizeMake(ceil(viewport.size.width * scale), ceil(viewport.size.height * scale));
    UIGraphicsImageRendererFormat *format = [UIGraphicsImageRendererFormat preferredFormat];
    format.scale = 1.0;
    format.opaque = YES;
    format.preferredRange = UIGraphicsImageRendererFormatRangeStandard;
    UIGraphicsImageRenderer *renderer = [[UIGraphicsImageRenderer alloc] initWithSize:size format:format];
    __block BOOL drawn = NO;
    NSData *jpeg = [renderer JPEGDataWithCompressionQuality:0.72 actions:^(UIGraphicsImageRendererContext *context) {
        [UIColor.blackColor setFill];
        [context fillRect:(CGRect){CGPointZero, size}];
        CGContextScaleCTM(context.CGContext, scale, scale);
        CGContextTranslateCTM(context.CGContext, -viewport.origin.x, -viewport.origin.y);
        drawn = [primary drawViewHierarchyInRect:viewport afterScreenUpdates:YES];
    }];
    return drawn ? jpeg : nil;
}

- (NSString *)documentsDirectory {
    NSArray<NSString *> *paths = NSSearchPathForDirectoriesInDomains(NSDocumentDirectory, NSUserDomainMask, YES);
    return paths.firstObject;
}

- (void)pollOnce {
    if (_processing) {
        return;
    }
    NSString *docs = [self documentsDirectory];
    if (docs.length == 0) {
        return;
    }
    NSString *inPath = [docs stringByAppendingPathComponent:kAppLoopUIInputFile];
    NSData *data = [NSData dataWithContentsOfFile:inPath];
    if (data.length == 0) {
        return;
    }

    NSError *jsonError = nil;
    id parsed = [NSJSONSerialization JSONObjectWithData:data options:0 error:&jsonError];
    if (jsonError != nil || ![parsed isKindOfClass:[NSDictionary class]]) {
        return;
    }

    NSDictionary *request = (NSDictionary *)parsed;
    id rawId = request[@"id"];
    if (![rawId isKindOfClass:[NSString class]] || [(NSString *)rawId length] == 0) {
        return;
    }
    NSString *requestId = (NSString *)rawId;
    if (_lastProcessedId != nil && [_lastProcessedId isEqualToString:requestId]) {
        return;
    }

    _processing = YES;
    _lastProcessedId = [requestId copy];

    id rawAction = request[@"action"];
    NSString *action = [rawAction isKindOfClass:[NSString class]] ? (NSString *)rawAction : @"";
    id rawTarget = request[@"target"];
    NSString *target = [rawTarget isKindOfClass:[NSString class]] ? (NSString *)rawTarget : nil;

    NSString *outPath = [docs stringByAppendingPathComponent:kAppLoopUIOutputFile];

    if ([action isEqualToString:@"probeEndpoint"]) {
        NSString *observed = AppLoopEndpointObservation();
        [self writeResponse:@{@"id": requestId, @"visible": @[], @"observation": observed,
                              @"ok": [observed isEqualToString:@"unknown"] ? @NO : @YES} toPath:outPath];
        _processing = NO;
        return;
    }

    dispatch_async(dispatch_get_main_queue(), ^{
        NSDictionary *response = [self handleAction:action target:target requestId:requestId];
        dispatch_async(self->_pollQueue, ^{
            [self writeResponse:response toPath:outPath];
            self->_processing = NO;
        });
    });
}

- (void)writeResponse:(NSDictionary *)response toPath:(NSString *)outPath {
    NSError *error = nil;
    NSData *jsonData = [NSJSONSerialization dataWithJSONObject:response options:0 error:&error];
    if (jsonData == nil || error != nil) {
        return;
    }
    [jsonData writeToFile:outPath options:NSDataWritingAtomic error:nil];
}

#pragma mark - Window & Accessibility Traversal (Main Thread Only)

- (NSArray<UIWindow *> *)visibleWindows {
    NSMutableArray<UIWindow *> *result = [NSMutableArray array];
    UIApplication *app = [UIApplication sharedApplication];
    if (app == nil) {
        return result;
    }

    for (UIScene *scene in app.connectedScenes) {
        if (![scene isKindOfClass:[UIWindowScene class]]) {
            continue;
        }
        UIWindowScene *windowScene = (UIWindowScene *)scene;
        for (UIWindow *window in windowScene.windows) {
            if (!window.hidden && window.alpha > 0.01 && !CGRectIsEmpty(window.bounds)) {
                [result addObject:window];
            }
        }
    }

    if (result.count == 0) {
#pragma clang diagnostic push
#pragma clang diagnostic ignored "-Wdeprecated-declarations"
        for (UIWindow *window in app.windows) {
            if (!window.hidden && window.alpha > 0.01 && !CGRectIsEmpty(window.bounds)) {
                [result addObject:window];
            }
        }
#pragma clang diagnostic pop
    }

    return result;
}

- (NSArray<UIWindow *> *)foregroundWindows {
    if ([UIApplication sharedApplication].applicationState != UIApplicationStateActive) {
        return @[];
    }
    NSMutableArray<UIWindow *> *result = [NSMutableArray array];
    for (UIWindow *window in [self visibleWindows]) {
        if (window.windowScene == nil ||
            window.windowScene.activationState == UISceneActivationStateForegroundActive) {
            [result addObject:window];
        }
    }
    return result;
}

- (BOOL)isReadyWithWindows:(NSArray<UIWindow *> *)windows {
    for (UIWindow *window in windows) {
        if (window.rootViewController.viewIfLoaded.window == window) {
            return YES;
        }
    }
    return NO;
}

- (NSString *)identifierForObject:(id)obj {
    if ([obj conformsToProtocol:@protocol(UIAccessibilityIdentification)] ||
        [obj respondsToSelector:@selector(accessibilityIdentifier)]) {
        NSString *ident = [obj accessibilityIdentifier];
        if ([ident isKindOfClass:[NSString class]] && ident.length > 0) {
            return ident;
        }
    }
    return nil;
}

- (BOOL)isViewVisible:(UIView *)view inWindow:(UIWindow *)window {
    if (view == nil || view.hidden || view.alpha <= 0.01) {
        return NO;
    }
    if (CGRectIsEmpty(view.bounds)) {
        return NO;
    }
    CGRect frameInWindow = [view convertRect:view.bounds toView:window];
    if (CGRectIsEmpty(frameInWindow) || CGRectIsNull(frameInWindow)) {
        return NO;
    }
    return CGRectIntersectsRect(frameInWindow, window.bounds);
}

- (BOOL)isAccessibilityElementVisible:(id)element inWindow:(UIWindow *)window {
    if ([element isKindOfClass:[UIView class]]) {
        return [self isViewVisible:(UIView *)element inWindow:window];
    }
    if ([element respondsToSelector:@selector(accessibilityFrame)]) {
        CGRect frame = [element accessibilityFrame];
        if (CGRectIsEmpty(frame) || CGRectIsNull(frame)) {
            return NO;
        }
        CGRect windowScreenFrame = window.screen ? window.screen.bounds : window.bounds;
        return CGRectIntersectsRect(frame, windowScreenFrame);
    }
    return YES;
}

- (void)collectFromObject:(id)obj
                 inWindow:(UIWindow *)window
                  visited:(NSHashTable *)visited
               visibleIds:(NSMutableArray<NSString *> *)visibleIds
                  seenIds:(NSMutableSet<NSString *> *)seenIds
             targetLookup:(NSString *)targetLookup
              foundTarget:(id __strong *)foundTarget {
    if (obj == nil || [visited containsObject:obj]) {
        return;
    }
    [visited addObject:obj];

    if ([obj isKindOfClass:[UIView class]]) {
        UIView *view = (UIView *)obj;
        if (view.hidden || view.alpha <= 0.01) {
            return;
        }
        BOOL visible = [self isViewVisible:view inWindow:window];
        if (visible) {
            NSString *ident = [self identifierForObject:view];
            if (ident != nil) {
                if (![seenIds containsObject:ident]) {
                    [seenIds addObject:ident];
                    [visibleIds addObject:ident];
                }
                if (targetLookup != nil && *foundTarget == nil && [ident isEqualToString:targetLookup]) {
                    *foundTarget = view;
                }
            }
        }

        // Traverse public accessibility elements (captures SwiftUI hosted elements).
        [self collectAccessibilityChildrenOf:view
                                    inWindow:window
                                     visited:visited
                                  visibleIds:visibleIds
                                     seenIds:seenIds
                                targetLookup:targetLookup
                                 foundTarget:foundTarget];

        // Traverse UIKit subviews.
        for (UIView *subview in view.subviews) {
            [self collectFromObject:subview
                           inWindow:window
                            visited:visited
                         visibleIds:visibleIds
                            seenIds:seenIds
                       targetLookup:targetLookup
                        foundTarget:foundTarget];
        }
        return;
    }

    // Non-UIView accessibility element (e.g. UIAccessibilityElement from SwiftUI).
    if ([self isAccessibilityElementVisible:obj inWindow:window]) {
        NSString *ident = [self identifierForObject:obj];
        if (ident != nil) {
            if (![seenIds containsObject:ident]) {
                [seenIds addObject:ident];
                [visibleIds addObject:ident];
            }
            if (targetLookup != nil && *foundTarget == nil && [ident isEqualToString:targetLookup]) {
                *foundTarget = obj;
            }
        }
    }

    [self collectAccessibilityChildrenOf:obj
                                inWindow:window
                                 visited:visited
                              visibleIds:visibleIds
                                 seenIds:seenIds
                            targetLookup:targetLookup
                             foundTarget:foundTarget];
}

- (void)collectAccessibilityChildrenOf:(id)container
                              inWindow:(UIWindow *)window
                               visited:(NSHashTable *)visited
                            visibleIds:(NSMutableArray<NSString *> *)visibleIds
                               seenIds:(NSMutableSet<NSString *> *)seenIds
                          targetLookup:(NSString *)targetLookup
                           foundTarget:(id __strong *)foundTarget {
    if ([container respondsToSelector:@selector(accessibilityElements)]) {
        NSArray *elements = [container accessibilityElements];
        if ([elements isKindOfClass:[NSArray class]] && elements.count > 0) {
            for (id child in elements) {
                [self collectFromObject:child
                               inWindow:window
                                visited:visited
                             visibleIds:visibleIds
                                seenIds:seenIds
                           targetLookup:targetLookup
                            foundTarget:foundTarget];
            }
            return;
        }
    }

    if ([container respondsToSelector:@selector(accessibilityElementCount)] &&
        [container respondsToSelector:@selector(accessibilityElementAtIndex:)]) {
        NSInteger count = [container accessibilityElementCount];
        if (count > 0 && count != NSNotFound && count < 4096) {
            for (NSInteger i = 0; i < count; i++) {
                id child = [container accessibilityElementAtIndex:i];
                if (child != nil) {
                    [self collectFromObject:child
                                   inWindow:window
                                    visited:visited
                                 visibleIds:visibleIds
                                    seenIds:seenIds
                               targetLookup:targetLookup
                                foundTarget:foundTarget];
                }
            }
        }
    }
}

- (NSArray<NSString *> *)snapshotVisibleAndFindTarget:(NSString *)target foundTarget:(id __strong *)foundTarget {
    NSMutableArray<NSString *> *visibleIds = [NSMutableArray array];
    NSMutableSet<NSString *> *seenIds = [NSMutableSet set];
    NSHashTable *visited = [NSHashTable hashTableWithOptions:NSPointerFunctionsObjectPointerPersonality];

    for (UIWindow *window in [self visibleWindows]) {
        [self collectFromObject:window
                       inWindow:window
                        visited:visited
                     visibleIds:visibleIds
                        seenIds:seenIds
                   targetLookup:target
                    foundTarget:foundTarget];
    }

    return visibleIds;
}

#pragma mark - UIKit Layout Checks (Main Thread Only)

- (BOOL)isForegroundTarget:(UIView *)view {
    UIWindow *window = view.window;
    if (window == nil || ![self isViewVisible:view inWindow:window]) {
        return NO;
    }
    for (UIView *ancestor = view.superview; ancestor != nil; ancestor = ancestor.superview) {
        if (ancestor.hidden || ancestor.alpha <= 0.01) {
            return NO;
        }
    }
    return YES;
}

- (NSString *)viewNamed:(NSString *)identifier
              inWindows:(NSArray<UIWindow *> *)windows
                  found:(UIView * __strong *)found {
    NSMutableArray<UIView *> *pending = [NSMutableArray arrayWithArray:windows];
    BOOL matched = NO;
    while (pending.count > 0) {
        UIView *view = pending.lastObject;
        [pending removeLastObject];
        [pending addObjectsFromArray:view.subviews];
        if (![[self identifierForObject:view] isEqualToString:identifier]) {
            continue;
        }
        matched = YES;
        if ([self isForegroundTarget:view]) {
            if (*found != nil) {
                return @"ambiguous_target";
            }
            *found = view;
        }
    }
    if (*found != nil) {
        return nil;
    }
    return matched ? @"target_not_visible" : @"target_not_found";
}

- (NSString *)hitReasonForView:(UIView *)view inWindows:(NSArray<UIWindow *> *)windows {
    if (![view isKindOfClass:[UIControl class]]) {
        return @"unsupported_target";
    }
    for (UIView *ancestor = view; ancestor != nil; ancestor = ancestor.superview) {
        if ([ancestor isKindOfClass:[UIControl class]] && !((UIControl *)ancestor).enabled) {
            return @"control_disabled";
        }
        if (!ancestor.userInteractionEnabled) {
            return @"interaction_disabled";
        }
    }

    UIWindow *window = view.window;
    CGPoint center = CGPointMake(CGRectGetMidX(view.bounds), CGRectGetMidY(view.bounds));
    CGPoint point = [view convertPoint:center toView:window];
    if (!CGRectContainsPoint(window.bounds, point)) {
        return @"outside_hit_region";
    }
    UIView *hit = [window hitTest:point withEvent:nil];
    if (hit != view) {
        for (UIView *ancestor = view; ancestor != nil; ancestor = ancestor.superview) {
            CGPoint local = [view convertPoint:center toView:ancestor];
            if (![ancestor pointInside:local withEvent:nil]) {
                return @"outside_hit_region";
            }
        }
        return @"intercepted";
    }
    // Window levels give an ordering across overlays. A public ordering for
    // overlapping windows at the same level is unavailable here.
    BOOL overlapping = NO;
    for (UIWindow *overlay in windows) {
        if (overlay == window || overlay.windowScene != window.windowScene ||
            overlay.windowLevel < window.windowLevel) {
            continue;
        }
        CGPoint local = [window convertPoint:point toWindow:overlay];
        if ([overlay hitTest:local withEvent:nil] != nil) {
            if (overlay.windowLevel > window.windowLevel) {
                return @"intercepted";
            }
            overlapping = YES;
        }
    }
    return overlapping ? @"overlapping_windows" : @"hittable";
}

- (NSDictionary *)widthCheckForView:(UIView *)view {
    if (![view isMemberOfClass:[UILabel class]]) {
        return @{@"reason": @"unsupported_target"};
    }
    UILabel *label = (UILabel *)view;
    NSString *text = label.text;
    if (label.numberOfLines != 1 || text.length == 0 ||
        [text rangeOfCharacterFromSet:NSCharacterSet.newlineCharacterSet].location != NSNotFound) {
        return @{@"reason": @"unsupported_target"};
    }
    for (UIView *ancestor = label; ancestor != nil; ancestor = ancestor.superview) {
        if (ancestor.layer.mask != nil) {
            return @{@"reason": @"unsupported_layout"};
        }
        if (ancestor != label && (ancestor == label.window || ancestor.clipsToBounds) &&
            !CGRectContainsRect(ancestor.bounds, [label convertRect:label.bounds toView:ancestor])) {
            return @{@"reason": @"clipped_bounds"};
        }
    }
    // Intrinsic size uses UILabel's current font and attributed content. A
    // preferred maximum width can constrain that measurement.
    CGSize natural = label.intrinsicContentSize;
    CGFloat available = CGRectGetWidth(label.bounds);
    if (label.preferredMaxLayoutWidth > 0 || !isfinite(natural.width) || !isfinite(natural.height) ||
        !isfinite(available) || natural.width <= 0 || available <= 0 || natural.height <= 0 ||
        natural.height > CGRectGetHeight(label.bounds)) {
        return @{@"reason": @"unsupported_layout"};
    }
    NSString *reason = @"text_fits";
    if (natural.width > available) {
        // UIKit does not expose the applied font size or tightening of a
        // UILabel. An unconstrained measurement cannot certify that case.
        reason = label.adjustsFontSizeToFitWidth || label.allowsDefaultTighteningForTruncation
            ? @"font_adjustment" : @"text_overflows";
    }
    return @{@"reason": reason, @"requiredWidth": @(natural.width), @"availableWidth": @(available)};
}

- (NSDictionary *)checkAction:(NSString *)action target:(NSString *)target requestId:(NSString *)requestId {
    NSArray<UIWindow *> *windows = [self foregroundWindows];
    if (![self isReadyWithWindows:windows]) {
        return @{@"id": requestId, @"ok": @NO, @"ready": @NO, @"visible": @[]};
    }
    UIView *view = nil;
    NSString *reason = [self viewNamed:target inWindows:windows found:&view];
    NSDictionary *check;
    if (reason != nil) {
        check = @{@"reason": reason};
    } else if ([action isEqualToString:@"hittable"]) {
        check = @{@"reason": [self hitReasonForView:view inWindows:windows]};
    } else {
        check = [self widthCheckForView:view];
    }
    return @{@"id": requestId, @"ok": @YES, @"ready": @YES, @"visible": @[], @"check": check};
}

#pragma mark - Safe Tap (Public UIKit & Accessibility APIs Only)

- (BOOL)performSafeTapOnObject:(id)target {
    if (target == nil) {
        return NO;
    }

    // 1. Direct UIControl activation.
    if ([target isKindOfClass:[UIControl class]]) {
        UIControl *control = (UIControl *)target;
        if (control.enabled && control.userInteractionEnabled) {
            [control sendActionsForControlEvents:UIControlEventTouchUpInside];
            return YES;
        }
    }

    // 2. Public UIAccessibilityAction activation (standard path for SwiftUI Button & UIAccessibilityElement).
    if ([target respondsToSelector:@selector(accessibilityActivate)]) {
        if ([target accessibilityActivate]) {
            return YES;
        }
    }

    // 3. Fallback: walk UIView superview chain for an enclosing UIControl or accessibilityActivate handler.
    UIView *view = [target isKindOfClass:[UIView class]] ? (UIView *)target : nil;
    if (view == nil && [target respondsToSelector:@selector(accessibilityContainer)]) {
        id container = [target accessibilityContainer];
        if ([container isKindOfClass:[UIView class]]) {
            view = (UIView *)container;
        }
    }

    UIView *cursor = view;
    while (cursor != nil) {
        if ([cursor isKindOfClass:[UIControl class]]) {
            UIControl *control = (UIControl *)cursor;
            if (control.enabled && control.userInteractionEnabled) {
                [control sendActionsForControlEvents:UIControlEventTouchUpInside];
                return YES;
            }
        }
        if (cursor != target && [cursor respondsToSelector:@selector(accessibilityActivate)]) {
            if ([cursor accessibilityActivate]) {
                return YES;
            }
        }
        cursor = cursor.superview;
    }

    return NO;
}

- (NSDictionary *)handleAction:(NSString *)action target:(NSString *)target requestId:(NSString *)requestId {
    if ([action isEqualToString:@"hittable"] || [action isEqualToString:@"notTruncated"]) {
        return [self checkAction:action target:target requestId:requestId];
    }
    if ([action isEqualToString:@"snapshot"]) {
        BOOL ready = [self isReadyWithWindows:[self foregroundWindows]];
        id unusedTarget = nil;
        NSArray<NSString *> *visible = [self snapshotVisibleAndFindTarget:nil foundTarget:&unusedTarget];
        return @{
            @"id": requestId,
            @"ok": @YES,
            @"ready": @(ready),
            @"visible": visible,
            @"error": [NSNull null]
        };
    }

    if ([action isEqualToString:@"tap"]) {
        if (target.length == 0) {
            id unusedTarget = nil;
            NSArray<NSString *> *visible = [self snapshotVisibleAndFindTarget:nil foundTarget:&unusedTarget];
            return @{
                @"id": requestId,
                @"ok": @NO,
                @"visible": visible,
                @"error": @"missing target"
            };
        }

        id foundTarget = nil;
        NSArray<NSString *> *visibleBefore = [self snapshotVisibleAndFindTarget:target foundTarget:&foundTarget];
        if (foundTarget == nil) {
            return @{
                @"id": requestId,
                @"ok": @NO,
                @"visible": visibleBefore,
                @"error": [NSString stringWithFormat:@"target not found: %@", target]
            };
        }

        BOOL tapped = [self performSafeTapOnObject:foundTarget];
        if (!tapped) {
            return @{
                @"id": requestId,
                @"ok": @NO,
                @"visible": visibleBefore,
                @"error": [NSString stringWithFormat:@"target not tappable: %@", target]
            };
        }

        // Briefly pump main runloop so immediate SwiftUI/UIKit state updates flush.
        [[NSRunLoop mainRunLoop] runUntilDate:[NSDate dateWithTimeIntervalSinceNow:0.05]];
        id unusedAfter = nil;
        NSArray<NSString *> *visibleAfter = [self snapshotVisibleAndFindTarget:nil foundTarget:&unusedAfter];
        return @{
            @"id": requestId,
            @"ok": @YES,
            @"visible": visibleAfter,
            @"error": [NSNull null]
        };
    }

    id unusedTarget = nil;
    NSArray<NSString *> *visible = [self snapshotVisibleAndFindTarget:nil foundTarget:&unusedTarget];
    return @{
        @"id": requestId,
        @"ok": @NO,
        @"visible": visible,
        @"error": [NSString stringWithFormat:@"unsupported action: %@", action]
    };
}

@end

__attribute__((constructor))
static void AppLoopUIBridgeInit(void) {
    @autoreleasepool {
        [[AppLoopUIBridge sharedBridge] start];
    }
}
