// Loaded only in our dedicated CaptureProbe. Replay the transported frame tape.
#import <UIKit/UIKit.h>
#import <dlfcn.h>

static void play(void) {
    NSString *dir = NSSearchPathForDirectoriesInDomains(NSDocumentDirectory, NSUserDomainMask, YES).firstObject;
    NSString *receipt = [dir stringByAppendingPathComponent:@"receipt"];
    NSData *frames = [NSData dataWithContentsOfFile:[dir stringByAppendingPathComponent:@"frames"]];
    void (*deliver)(const unsigned char *,int,int) = dlsym(RTLD_DEFAULT,"ALDeliver");
    const NSUInteger stride = 640*480*4;
    if (!deliver || !frames.length || frames.length % stride) {
        [@"invalid input or missing symbol" writeToFile:receipt atomically:YES encoding:NSUTF8StringEncoding error:nil];
        return;
    }
    for (NSUInteger i=0;i<frames.length/stride;i++) {
        dispatch_after(dispatch_time(DISPATCH_TIME_NOW, (i+1)*250*NSEC_PER_MSEC),dispatch_get_main_queue(), ^{
            deliver((const unsigned char *)frames.bytes+i*stride,640,480);
            if ((i+1)*stride == frames.length)
                [@(i+1).stringValue writeToFile:receipt atomically:YES encoding:NSUTF8StringEncoding error:nil];
        });
    }
}

__attribute__((constructor)) static void setup(void) {
    @autoreleasepool {
        [[NSNotificationCenter defaultCenter] addObserverForName:UIApplicationDidFinishLaunchingNotification
            object:nil queue:nil usingBlock:^(NSNotification *note) {
                dispatch_async(dispatch_get_main_queue(), ^{ play(); });
            }];
    }
}
