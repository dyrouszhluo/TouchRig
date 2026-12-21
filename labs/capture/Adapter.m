#import "Adapter.h"

static char deliveryQueueKey;

@implementation ALCaptureAdapter {
    AVCaptureVideoDataOutput *_output;
    dispatch_queue_t _queue;
    BOOL _running;
    uint64_t _delivered;
}

- (ALInputStatus)status {
    BOOL subscribed = _output.sampleBufferDelegate != nil &&
                      _output.sampleBufferCallbackQueue == _queue && _queue != nil;
    return (ALInputStatus){"AVCaptureVideoDataOutputDelegate", subscribed, _running, _delivered};
}

- (void)onQueue:(dispatch_block_t)block {
    if (!_queue || dispatch_get_specific(&deliveryQueueKey) == (__bridge void *)_queue) {
        block();
    } else {
        dispatch_sync(_queue, block);
    }
}

- (ALInputStatus)prepare:(AVCaptureVideoDataOutput *)output {
    // Prepare once, before starting the source. Its delegate queue must be serial.
    if (!_output && output.sampleBufferDelegate && output.sampleBufferCallbackQueue) {
        _output = output;
        _queue = output.sampleBufferCallbackQueue;
        dispatch_queue_set_specific(_queue, &deliveryQueueKey, (__bridge void *)_queue, NULL);
    }
    __block ALInputStatus status;
    [self onQueue:^{ status = [self status]; }];
    return status;
}

- (ALInputStatus)start {
    __block ALInputStatus status;
    [self onQueue:^{
        _running = [self status].subscribed;
        status = [self status];
    }];
    return status;
}

- (ALInputStatus)stop {
    __block ALInputStatus status;
    [self onQueue:^{
        _running = NO;
        status = [self status];
    }];
    return status;
}

- (BOOL)deliverFrame:(ALFrame)frame {
    if (!frame.bytes || frame.timestampNanoseconds < 0 || !frame.width || !frame.height ||
        frame.width > INT32_MAX / 4 || frame.height > INT32_MAX ||
        frame.rowBytes < frame.width * 4 || frame.height > frame.byteCount / frame.rowBytes) {
        return NO;
    }

    __block BOOL delivered = NO;
    [self onQueue:^{
        id<AVCaptureVideoDataOutputSampleBufferDelegate> delegate = _output.sampleBufferDelegate;
        if (!_running || _output.sampleBufferCallbackQueue != _queue ||
            ![delegate respondsToSelector:@selector(captureOutput:didOutputSampleBuffer:fromConnection:)]) {
            return;
        }

        CVPixelBufferRef pixels = NULL;
        if (CVPixelBufferCreate(kCFAllocatorDefault, frame.width, frame.height,
                                kCVPixelFormatType_32BGRA, NULL, &pixels) != kCVReturnSuccess) {
            return;
        }
        if (CVPixelBufferLockBaseAddress(pixels, 0) != kCVReturnSuccess) {
            CFRelease(pixels);
            return;
        }
        uint8_t *destination = CVPixelBufferGetBaseAddress(pixels);
        size_t destinationStride = CVPixelBufferGetBytesPerRow(pixels);
        for (size_t row = 0; row < frame.height; row++) {
            memcpy(destination + row * destinationStride, frame.bytes + row * frame.rowBytes, frame.width * 4);
        }
        CVPixelBufferUnlockBaseAddress(pixels, 0);

        CMVideoFormatDescriptionRef description = NULL;
        CMSampleBufferRef sample = NULL;
        CMSampleTimingInfo timing = {kCMTimeInvalid, CMTimeMake(frame.timestampNanoseconds, NSEC_PER_SEC), kCMTimeInvalid};
        if (CMVideoFormatDescriptionCreateForImageBuffer(kCFAllocatorDefault, pixels, &description) == noErr) {
            CMSampleBufferCreateReadyWithImageBuffer(kCFAllocatorDefault, pixels, description, &timing, &sample);
            CFRelease(description);
        }
        CFRelease(pixels);

        if (sample) {
            // The linked probe has no capture session connection.
#pragma clang diagnostic push
#pragma clang diagnostic ignored "-Wnonnull"
            [delegate captureOutput:_output didOutputSampleBuffer:sample fromConnection:(id)nil];
#pragma clang diagnostic pop
            CFRelease(sample);
            _delivered++;
            delivered = YES;
        }
    }];
    return delivered;
}

@end
