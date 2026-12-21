#import <TargetConditionals.h>
#import <stdint.h>

#if TARGET_OS_SIMULATOR
int32_t legacy_camera_available(void) {
    return 0;
}
#else
int32_t legacy_camera_available(void) {
    return 1;
}
#endif
