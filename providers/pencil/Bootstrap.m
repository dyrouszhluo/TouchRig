#import <Foundation/Foundation.h>
#import <TargetConditionals.h>

#if TARGET_OS_SIMULATOR
extern void AppLoopStartPencil(void);

__attribute__((constructor))
static void AppLoopPencilBootstrap(void) {
    @autoreleasepool {
        NSDictionary<NSString *, NSString *> *env = NSProcessInfo.processInfo.environment;
        NSString *target = env[@"APPLOOP_TARGET_BUNDLE"];
        if ([env[@"APPLOOP_PENCIL"] isEqualToString:@"1"] && target.length > 0 &&
            [target isEqualToString:NSBundle.mainBundle.bundleIdentifier]) {
            dispatch_async(dispatch_get_main_queue(), ^{
                AppLoopStartPencil();
            });
        }
    }
}
#endif
