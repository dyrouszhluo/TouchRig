#import "AppLoopInspection.h"

static const NSUInteger kNodeLimit = 350;
static const NSUInteger kVisitLimit = 8192;
static const NSUInteger kDepthLimit = 64;
static const CGFloat kViewportLimit = 16384;

static BOOL UsableRect(CGRect rect) {
    return isfinite(rect.origin.x) && isfinite(rect.origin.y) &&
        isfinite(rect.size.width) && isfinite(rect.size.height) && !CGRectIsEmpty(rect);
}

static BOOL UsableViewport(CGRect rect) {
    return UsableRect(rect) && rect.size.width <= kViewportLimit && rect.size.height <= kViewportLimit;
}

NSData *AppLoopWindowJPEG(UIWindow *window, NSArray<NSValue *> *redactions, BOOL afterScreenUpdates) {
    CGRect viewport = window.bounds;
    if (window == nil || !UsableViewport(viewport)) return nil;
    CGFloat scale = MIN(1.0, MIN(1200.0 / viewport.size.width, 850.0 / viewport.size.height));
    CGSize size = CGSizeMake(MIN(1200.0, ceil(viewport.size.width * scale)),
                             MIN(850.0, ceil(viewport.size.height * scale)));
    CGFloat scaleX = afterScreenUpdates ? scale : size.width / viewport.size.width;
    CGFloat scaleY = afterScreenUpdates ? scale : size.height / viewport.size.height;
    UIGraphicsImageRendererFormat *format = [UIGraphicsImageRendererFormat preferredFormat];
    format.scale = 1.0;
    format.opaque = YES;
    format.preferredRange = UIGraphicsImageRendererFormatRangeStandard;
    UIGraphicsImageRenderer *renderer = [[UIGraphicsImageRenderer alloc] initWithSize:size format:format];
    __block BOOL drawn = NO;
    NSData *jpeg = [renderer JPEGDataWithCompressionQuality:0.72 actions:^(UIGraphicsImageRendererContext *context) {
        [UIColor.blackColor setFill];
        [context fillRect:(CGRect){CGPointZero, size}];
        CGContextScaleCTM(context.CGContext, scaleX, scaleY);
        CGContextTranslateCTM(context.CGContext, -viewport.origin.x, -viewport.origin.y);
        CGContextSaveGState(context.CGContext);
        drawn = [window drawViewHierarchyInRect:viewport afterScreenUpdates:afterScreenUpdates];
        CGContextRestoreGState(context.CGContext);
        [UIColor.blackColor setFill];
        for (NSValue *redaction in redactions) {
            [context fillRect:CGRectInset(redaction.CGRectValue, -4 / scaleX, -4 / scaleY)];
        }
    }];
    return drawn ? jpeg : nil;
}

static BOOL Hidden(UIView *view) {
    return view.hidden || view.alpha <= 0.01;
}

static BOOL RedactsContent(UIView *view) {
    if ([view isKindOfClass:[UITextField class]] ||
        ([view respondsToSelector:@selector(isSecureTextEntry)] &&
         [(id<UITextInputTraits>)view isSecureTextEntry])) return YES;
    if ([view isKindOfClass:[UITextView class]]) return ((UITextView *)view).editable;
    return [view conformsToProtocol:@protocol(UITextInput)] ||
        [view isKindOfClass:NSClassFromString(@"WKWebView")] ||
        [view isKindOfClass:NSClassFromString(@"UIWebView")];
}

static BOOL StableGeometry(UIView *view) {
    for (UIView *cursor = view; cursor != nil; cursor = cursor.superview) {
        CALayer *layer = cursor.layer;
        CALayer *visible = layer.presentationLayer;
        if (visible && (!CGRectEqualToRect(visible.bounds, layer.bounds) ||
                        !CGPointEqualToPoint(visible.position, layer.position) ||
                        !CGPointEqualToPoint(visible.anchorPoint, layer.anchorPoint) ||
                        !CATransform3DEqualToTransform(visible.transform, layer.transform) ||
                        !CATransform3DEqualToTransform(visible.sublayerTransform, layer.sublayerTransform) ||
                        visible.hidden != layer.hidden || visible.opacity != layer.opacity)) return NO;
    }
    return YES;
}

// All visual branches are checked for masking even when the public hierarchy is truncated.
static BOOL CollectRedactions(UIView *view, UIWindow *window, NSMutableArray<NSValue *> *redactions,
                              BOOL redact, NSUInteger depth, NSUInteger *remaining) {
    if (*remaining == 0 || depth > kDepthLimit) return NO;
    (*remaining)--;
    if (view.hidden || view.alpha == 0) {
        // A disappearing secure/text input may still be present in the rendered frame.
        CALayer *visible = view.layer.presentationLayer;
        if (visible == nil || visible.hidden || visible.opacity == 0) return YES;
    }
    redact = redact || RedactsContent(view);
    if (redact) {
        if (!StableGeometry(view)) return NO;
        CGRect bounds = [view convertRect:view.bounds toView:window];
        if (!CGRectIsEmpty(view.bounds) && !UsableRect(bounds)) return NO;
        if (UsableRect(bounds)) [redactions addObject:[NSValue valueWithCGRect:bounds]];
    }
    for (UIView *child in view.subviews) {
        if (!CollectRedactions(child, window, redactions, redact, depth + 1, remaining)) return NO;
    }
    return YES;
}

static NSArray *AccessibilityChildren(id object) {
    if ([object respondsToSelector:@selector(accessibilityElements)]) {
        NSArray *elements = [object accessibilityElements];
        if ([elements isKindOfClass:[NSArray class]] && elements.count > 0) return elements;
    }
    return nil;
}

static NSUInteger AccessibilityCount(id object) {
    if (![object respondsToSelector:@selector(accessibilityElementCount)] ||
        ![object respondsToSelector:@selector(accessibilityElementAtIndex:)]) return 0;
    NSInteger count = [object accessibilityElementCount];
    return count > 0 && count != NSNotFound ? (NSUInteger)count : 0;
}

static UIAccessibilityTraits Traits(id object) {
    return [object respondsToSelector:@selector(accessibilityTraits)] ? [object accessibilityTraits] : 0;
}

static CGRect AccessibilityBounds(id object, UIWindow *window) {
    if (![object respondsToSelector:@selector(accessibilityFrame)]) return CGRectNull;
    CGRect screenFrame = [object accessibilityFrame];
    if (!UsableRect(screenFrame)) return CGRectNull;
    return [window convertRect:screenFrame fromCoordinateSpace:window.screen.coordinateSpace];
}

static CGRect ViewBounds(UIView *view, UIWindow *window) {
    CALayer *layer = view.layer.presentationLayer;
    CALayer *root = window.layer.presentationLayer;
    if (layer == nil || root == nil) return [view convertRect:view.bounds toView:window];
    return [layer convertRect:layer.bounds toLayer:root];
}

static UIControlEvents TapEvents(UIControl *control) {
    // A menu, switch, text field, or slider must report real activation through
    // UIKit's accessibility action rather than a fabricated value-change event.
    if ([control isKindOfClass:[UIButton class]] && ((UIButton *)control).showsMenuAsPrimaryAction) return 0;
    UIControlEvents events = control.allControlEvents;
    if (events & UIControlEventTouchUpInside) return UIControlEventTouchUpInside;
    if (events & UIControlEventPrimaryActionTriggered) return UIControlEventPrimaryActionTriggered;
    return 0;
}

static BOOL IsEnabled(id object) {
    return !(Traits(object) & UIAccessibilityTraitNotEnabled) &&
        (![object isKindOfClass:[UIControl class]] || ((UIControl *)object).enabled);
}

static BOOL IsScrollView(id object) {
    return [object isKindOfClass:[UIScrollView class]] && ((UIScrollView *)object).scrollEnabled;
}

static BOOL IsActionElement(id object) {
    return (Traits(object) & (UIAccessibilityTraitButton | UIAccessibilityTraitLink)) != 0;
}

static NSString *SafeIdentifier(id object) {
    if (![object respondsToSelector:@selector(accessibilityIdentifier)]) return nil;
    NSString *value = [object accessibilityIdentifier];
    if (![value isKindOfClass:[NSString class]] || value.length == 0 || value.length > 80) return nil;
    static NSRegularExpression *pattern;
    static dispatch_once_t once;
    dispatch_once(&once, ^{
        pattern = [NSRegularExpression regularExpressionWithPattern:
            @"\\A(?!(?:[A-Fa-f0-9]{16,}|[A-Fa-f0-9]{8}(?:-[A-Fa-f0-9]{4}){3}-[A-Fa-f0-9]{12})\\z)[A-Za-z_][A-Za-z_0-9.-]{0,79}\\z"
            options:0 error:nil];
    });
    return [pattern numberOfMatchesInString:value options:0 range:NSMakeRange(0, value.length)] == 1 ? value : nil;
}

static NSString *StaticLabel(id object) {
    NSString *value = nil;
    if ([object isKindOfClass:[UIButton class]]) value = ((UIButton *)object).currentTitle;
    if ([object isKindOfClass:[UILabel class]]) value = ((UILabel *)object).text;
    if (value.length == 0) return nil;
    // Keep local display text one line, with a bounded amount of input work.
    NSUInteger length = MIN(value.length, 96);
    if (CFStringIsSurrogateHighCharacter([value characterAtIndex:length - 1])) length--;
    NSString *bounded = [value substringToIndex:length];
    NSMutableCharacterSet *separators = [NSCharacterSet.controlCharacterSet mutableCopy];
    [separators formUnionWithCharacterSet:NSCharacterSet.whitespaceAndNewlineCharacterSet];
    NSMutableArray<NSString *> *words = [NSMutableArray array];
    for (NSString *word in [bounded componentsSeparatedByCharactersInSet:separators]) {
        if (word.length > 0) [words addObject:word];
    }
    NSString *label = [words componentsJoinedByString:@" "];
    return label.length > 0 ? label : nil;
}

@interface AppLoopHierarchy : NSObject
- (instancetype)initWithWindow:(UIWindow *)window redactions:(NSArray<NSValue *> *)redactions;
- (void)collect;
@property(nonatomic, readonly) NSArray<NSDictionary *> *nodes;
@property(nonatomic, readonly) BOOL truncated;
@end

@implementation AppLoopHierarchy {
    UIWindow *_window;
    NSArray<NSValue *> *_redactions;
    NSHashTable *_visited;
    NSMutableArray<NSDictionary *> *_nodes;
    NSUInteger _remaining;
    BOOL _truncated;
}

- (instancetype)initWithWindow:(UIWindow *)window redactions:(NSArray<NSValue *> *)redactions {
    self = [super init];
    if (self) {
        _window = window;
        _redactions = redactions;
        _visited = [NSHashTable hashTableWithOptions:NSPointerFunctionsObjectPointerPersonality];
        _nodes = [NSMutableArray array];
        _remaining = kVisitLimit;
    }
    return self;
}

- (NSArray<NSDictionary *> *)nodes { return _nodes; }
- (BOOL)truncated { return _truncated; }

- (void)collect {
    [self visit:_window parent:NSNull.null clip:_window.bounds enabled:YES interactive:YES depth:0];
}

- (void)visit:(id)object parent:(id)parent clip:(CGRect)clip enabled:(BOOL)enabled
  interactive:(BOOL)interactive depth:(NSUInteger)depth {
    if (object == nil || [_visited containsObject:object] || _truncated) return;
    if (_remaining == 0 || _nodes.count >= kNodeLimit || depth > kDepthLimit) {
        _truncated = YES;
        return;
    }
    _remaining--;
    [_visited addObject:object];

    UIView *view = [object isKindOfClass:[UIView class]] ? object : nil;
    // UIWindow is the root, not a descendant. Its inherited .window can be nil.
    if (view != nil && (Hidden(view) || (view != _window && view.window != _window))) return;
    CGRect frame = view == _window ? _window.bounds : CGRectNull;
    if (view != _window) {
        frame = view != nil ? ViewBounds(view, _window) : AccessibilityBounds(object, _window);
    }
    CGRect bounds = UsableRect(frame) ? CGRectIntersection(frame, clip) : CGRectNull;
    enabled = enabled && IsEnabled(object);
    interactive = interactive && (view == nil || view.userInteractionEnabled);
    BOOL redacted = view != nil && RedactsContent(view);

    if (UsableRect(bounds)) {
        NSNumber *index = @(_nodes.count);
        NSString *name = NSStringFromClass([object class]);
        if (name.length == 0 || name.length > 160) name = view != nil ? @"UIView" : @"UIAccessibilityElement";
        CGRect viewport = _window.bounds;
        NSArray *coordinates = view == _window
            ? @[@0, @0, @(viewport.size.width), @(viewport.size.height)]
            : @[@(MAX(0, CGRectGetMinX(bounds) - viewport.origin.x)),
                @(MAX(0, CGRectGetMinY(bounds) - viewport.origin.y)),
                @(MIN(viewport.size.width, CGRectGetMaxX(bounds) - viewport.origin.x)),
                @(MIN(viewport.size.height, CGRectGetMaxY(bounds) - viewport.origin.y))];
        BOOL control = [object isKindOfClass:[UIControl class]] && TapEvents(object) != 0;
        BOOL clickable = enabled && interactive && !redacted && (control || IsActionElement(object));
        BOOL scrollable = enabled && interactive && !redacted && IsScrollView(object);
        NSMutableDictionary *node = [@{@"index": index, @"parent": parent, @"class": name,
            @"bounds": coordinates, @"clickable": @(clickable),
            @"enabled": @(enabled), @"scrollable": @(scrollable)} mutableCopy];
        BOOL overlapsRedaction = NO;
        // Geometry containers can enclose an input without exposing its contents.
        if ([object isKindOfClass:[UILabel class]] || [object isKindOfClass:[UIButton class]] || view == nil) {
            for (NSValue *mask in _redactions) {
                if (CGRectIntersectsRect(bounds, mask.CGRectValue)) {
                    overlapsRedaction = YES;
                    break;
                }
            }
        }
        if (!redacted && !overlapsRedaction) {
            NSString *identifier = SafeIdentifier(object);
            NSString *label = StaticLabel(object);
            if (identifier != nil) node[@"identifier"] = identifier;
            if (label != nil) node[@"label"] = label;
        }
        [_nodes addObject:node];
        parent = index;
    }
    if (redacted) return;
    if (view.clipsToBounds) clip = bounds;
    if (!UsableRect(clip)) return;

    // Keep actual UIKit parents before alternate accessibility references.
    for (UIView *child in view.subviews) {
        [self visit:child parent:parent clip:clip enabled:enabled interactive:interactive depth:depth + 1];
        if (_truncated) return;
    }
    if (view.accessibilityElementsHidden) return;
    NSArray *elements = AccessibilityChildren(object);
    NSUInteger count = elements != nil ? elements.count : AccessibilityCount(object);
    for (NSUInteger index = 0; index < count; index++) {
        if (_remaining == 0) {
            _truncated = YES;
            return;
        }
        _remaining--;
        id child = elements != nil ? elements[index] : [object accessibilityElementAtIndex:(NSInteger)index];
        // UIView objects must be collected from their visual parents. An input
        // container could otherwise expose a descendant through an AX reference.
        if (![child isKindOfClass:[UIView class]]) {
            [self visit:child parent:parent clip:clip enabled:enabled interactive:interactive depth:depth + 1];
        }
        if (_truncated) return;
    }
}
@end

NSData *AppLoopInspectWindow(UIWindow *window) {
    if (window == nil || !UsableViewport(window.bounds)) return nil;
    [window layoutIfNeeded];
    CGRect viewport = window.bounds;
    if (!UsableViewport(viewport)) return nil;
    NSUInteger remaining = kVisitLimit;
    NSMutableArray<NSValue *> *redactions = [NSMutableArray array];
    if (!CollectRedactions(window, window, redactions, NO, 0, &remaining)) return nil;

    // These are captured synchronously on one main-queue turn, without pumping
    // the run loop or mixing in a different window or an earlier preview.
    uint64_t capturedAt = (uint64_t)(NSDate.date.timeIntervalSince1970 * 1000.0);
    NSData *jpeg = AppLoopWindowJPEG(window, redactions, NO);
    if (jpeg.length == 0 || jpeg.length > 2 * 1024 * 1024) return nil;
    AppLoopHierarchy *hierarchy = [[AppLoopHierarchy alloc] initWithWindow:window redactions:redactions];
    [hierarchy collect];
    if (!CGRectEqualToRect(viewport, window.bounds) || hierarchy.nodes.count == 0) return nil;
    return [NSJSONSerialization dataWithJSONObject:@{
        @"mimeType": @"image/jpeg", @"data": [jpeg base64EncodedStringWithOptions:0],
        @"width": @(viewport.size.width), @"height": @(viewport.size.height), @"unit": @"pt",
        @"nodes": hierarchy.nodes, @"truncated": @(hierarchy.truncated), @"consistency": @"sameTurn",
        @"capturedAt": @(capturedAt)
    } options:0 error:nil];
}

static BOOL UnitCoordinate(id coordinate) {
    if (![coordinate isKindOfClass:[NSNumber class]] ||
        CFGetTypeID((__bridge CFTypeRef)coordinate) == CFBooleanGetTypeID()) return NO;
    double value = [coordinate doubleValue];
    return isfinite(value) && value >= 0 && value <= 1;
}

static CGPoint WindowPoint(CGRect bounds, NSNumber *x, NSNumber *y) {
    return CGPointMake(MIN(CGRectGetMinX(bounds) + bounds.size.width * x.doubleValue,
                           nextafter(CGRectGetMaxX(bounds), -INFINITY)),
                       MIN(CGRectGetMinY(bounds) + bounds.size.height * y.doubleValue,
                           nextafter(CGRectGetMaxY(bounds), -INFINITY)));
}

static BOOL ActivateAccessibilityAtPoint(id owner, UIWindow *window, CGPoint point,
                                         NSHashTable *visited, NSUInteger depth, NSUInteger *remaining) {
    if (depth > kDepthLimit || *remaining == 0 || [visited containsObject:owner] ||
        !IsEnabled(owner) || [owner accessibilityElementsHidden]) return NO;
    [visited addObject:owner];
    NSArray *elements = AccessibilityChildren(owner);
    NSUInteger count = elements != nil ? elements.count : AccessibilityCount(owner);
    for (NSUInteger index = 0; index < count && *remaining > 0; index++) {
        (*remaining)--;
        id child = elements != nil ? elements[index] : [owner accessibilityElementAtIndex:(NSInteger)index];
        if (child == nil || [child isKindOfClass:[UIView class]] || !IsEnabled(child) ||
            [child accessibilityElementsHidden]) continue;
        CGRect bounds = AccessibilityBounds(child, window);
        if (UsableRect(bounds) && !CGRectContainsPoint(bounds, point)) continue;
        if (ActivateAccessibilityAtPoint(child, window, point, visited, depth + 1, remaining)) return YES;
        if (UsableRect(bounds) && IsActionElement(child) && [child accessibilityActivate]) return YES;
    }
    return NO;
}

static BOOL Tap(UIView *hit, UIWindow *window, CGPoint point) {
    // Do not bypass a disabled control to activate an enclosing container.
    for (UIView *view = hit; view != nil; view = view.superview) {
        if (!IsEnabled(view)) return NO;
    }
    NSUInteger remaining = kVisitLimit;
    NSHashTable *visited = [NSHashTable hashTableWithOptions:NSPointerFunctionsObjectPointerPersonality];
    for (UIView *view = hit; view != nil; view = view.superview) {
        if ([view accessibilityActivate]) return YES;
        if ([view isKindOfClass:[UIControl class]]) {
            UIControl *control = (UIControl *)view;
            UIControlEvents events = TapEvents(control);
            if (events != 0) {
                [control sendActionsForControlEvents:events];
                return YES;
            }
        }
        CGPoint local = [view convertPoint:point fromView:window];
        if ([view pointInside:local withEvent:nil] &&
            ActivateAccessibilityAtPoint(view, window, point, visited, 0, &remaining)) return YES;
    }
    return NO;
}

static BOOL Swipe(UIView *hit, UIWindow *window, CGPoint start, CGPoint end) {
    for (UIView *view = hit; view != nil; view = view.superview) {
        if (!IsScrollView(view)) continue;
        UIScrollView *scroll = (UIScrollView *)view;
        CGPoint from = [scroll convertPoint:start fromView:window];
        CGPoint to = [scroll convertPoint:end fromView:window];
        CGPoint previous = scroll.contentOffset;
        UIEdgeInsets inset = scroll.adjustedContentInset;
        CGFloat minX = -inset.left;
        CGFloat minY = -inset.top;
        CGFloat maxX = MAX(minX, scroll.contentSize.width - scroll.bounds.size.width + inset.right);
        CGFloat maxY = MAX(minY, scroll.contentSize.height - scroll.bounds.size.height + inset.bottom);
        CGPoint next = previous;
        CGFloat dx = from.x - to.x;
        CGFloat dy = from.y - to.y;
        if (fabs(dx) >= 1 && maxX > minX) next.x = MIN(maxX, MAX(minX, previous.x + dx));
        if (fabs(dy) >= 1 && maxY > minY) next.y = MIN(maxY, MAX(minY, previous.y + dy));
        if (!isfinite(next.x) || !isfinite(next.y) || CGPointEqualToPoint(previous, next)) continue;
        [scroll setContentOffset:next animated:NO];
        if (!CGPointEqualToPoint(previous, scroll.contentOffset)) return YES;
    }
    return NO;
}

NSString *AppLoopPerformCoordinateAction(UIWindow *window, NSString *action, NSDictionary *request) {
    BOOL swipe = [action isEqualToString:@"swipe"];
    if (!UnitCoordinate(request[@"x"]) || !UnitCoordinate(request[@"y"]) ||
        (swipe && (!UnitCoordinate(request[@"endX"]) || !UnitCoordinate(request[@"endY"])))) {
        return @"invalid coordinates";
    }
    if (window == nil || !UsableViewport(window.bounds)) return @"no foreground content window";
    [window layoutIfNeeded];
    CGRect viewport = window.bounds;
    if (!UsableViewport(viewport)) return @"no foreground content window";
    CGPoint start = WindowPoint(viewport, request[@"x"], request[@"y"]);
    for (UIWindow *overlay in window.windowScene.windows) {
        if (overlay == window || overlay.windowLevel <= window.windowLevel || Hidden(overlay)) continue;
        CGPoint local = [window convertPoint:start toWindow:overlay];
        if ([overlay hitTest:local withEvent:nil] != nil) return @"point is intercepted by another window";
    }

    UIView *hit = [window hitTest:start withEvent:nil];
    if (hit == nil) return @"no target at point";
    if (!swipe) return Tap(hit, window, start) ? nil : @"no supported tap target at point";
    CGPoint end = WindowPoint(viewport, request[@"endX"], request[@"endY"]);
    return Swipe(hit, window, start, end) ? nil : @"no scroll view moved";
}
