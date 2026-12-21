#import "LiveSource.h"
#import "FrameSource.h"

#import <arpa/inet.h>
#import <errno.h>
#import <fcntl.h>
#import <math.h>
#import <poll.h>
#import <sys/socket.h>
#import <unistd.h>

enum { ALMaxPCMBytes = 32000, ALMaxAudioPackets = 50, ALHeaderBytes = 5 };
static const NSTimeInterval socketTimeout = 3;
static const NSTimeInterval audioBurstGrace = 0.15;

static uint16_t streamPort(NSString *text) {
    unsigned int port = 0;
    for (NSUInteger i = 0; i < text.length; i++) {
        unichar digit = [text characterAtIndex:i];
        if (digit < '0' || digit > '9') {
            return 0;
        }
        port = port * 10 + digit - '0';
        if (port > UINT16_MAX) {
            return 0;
        }
    }
    return (uint16_t)port;
}

static BOOL validToken(NSString *token) {
    if (token.length != 64) {
        return NO;
    }
    for (NSUInteger i = 0; i < token.length; i++) {
        unichar digit = [token characterAtIndex:i];
        if (!((digit >= '0' && digit <= '9') || (digit >= 'a' && digit <= 'f'))) {
            return NO;
        }
    }
    return YES;
}

static NSTimeInterval now(void) {
    return NSProcessInfo.processInfo.systemUptime;
}

// A zero deadline permits a silent connection when both sources are off.
static int waitSocket(int fd, short events, NSTimeInterval deadline) {
    struct pollfd socket = {.fd = fd, .events = events};
    for (;;) {
        int milliseconds = -1;
        if (deadline) {
            NSTimeInterval remaining = deadline - now();
            if (remaining <= 0) {
                return 0;
            }
            milliseconds = (int)ceil(remaining * 1000);
        }
        int result = poll(&socket, 1, milliseconds);
        if (result >= 0 || errno != EINTR) {
            return result;
        }
    }
}

static BOOL connectSocket(int fd, uint16_t port, NSTimeInterval deadline) {
    const struct sockaddr_in address = {
        .sin_len = sizeof(address), .sin_family = AF_INET,
        .sin_port = htons(port), .sin_addr.s_addr = htonl(INADDR_LOOPBACK),
    };
    if (connect(fd, (const struct sockaddr *)&address, sizeof(address)) == 0) {
        return YES;
    }
    if (errno != EINPROGRESS || waitSocket(fd, POLLOUT, deadline) <= 0) {
        return NO;
    }
    int error = 0;
    socklen_t length = sizeof(error);
    return getsockopt(fd, SOL_SOCKET, SO_ERROR, &error, &length) == 0 && error == 0;
}

static BOOL writeGreeting(int fd, NSData *greeting, NSTimeInterval deadline) {
    const uint8_t *bytes = greeting.bytes;
    for (NSUInteger offset = 0; offset < greeting.length;) {
        if (waitSocket(fd, POLLOUT, deadline) <= 0) {
            return NO;
        }
        ssize_t result = send(fd, bytes + offset, greeting.length - offset, 0);
        if (result > 0) {
            offset += (NSUInteger)result;
        } else if (result == 0 || (errno != EINTR && errno != EAGAIN && errno != EWOULDBLOCK)) {
            return NO;
        }
    }
    return YES;
}

@implementation ALLiveSource {
    NSData *_video;
    NSMutableArray<NSData *> *_audio;
    NSUInteger _audioBytes, _generation;
    ALLiveCounts _counts[2];
    dispatch_source_t _wakeup[2];
    dispatch_semaphore_t _audioSpace;
    NSTimeInterval _audioBurstDeadline;
    BOOL _connected, _seen[2];
    NSString *_error;

    uint8_t _header[ALHeaderBytes];
    NSUInteger _headerLength, _payloadLength;
    NSMutableData *_payload;
}

- (nullable instancetype)initWithEnvironment:(NSDictionary<NSString *, NSString *> *)environment {
    NSString *portText = environment[@"APPLOOP_MEDIA_PORT"];
    NSString *token = environment[@"APPLOOP_MEDIA_TOKEN"];
    NSString *streamPortText = environment[@"APPLOOP_STREAM_PORT"];
    BOOL runtimeConfigured = environment[@"APPLOOP_STREAM_KEY"] != nil;

    if (!portText && !token) {
        if (runtimeConfigured) {
            return nil;
        }
        portText = streamPortText;
        token = environment[@"APPLOOP_STREAM_TOKEN"];
        if (!portText && !token) {
            return nil;
        }
    }

    if ((self = [super init])) {
        _audio = [NSMutableArray array];
        uint16_t port = portText.length <= 5 ? streamPort(portText) : 0;
        if (port && validToken(token) && !(runtimeConfigured && port == streamPort(streamPortText))) {
            NSData *greeting = [[NSString stringWithFormat:@"APPLOOP/2 %@\n", token] dataUsingEncoding:NSASCIIStringEncoding];
            dispatch_queue_t queue = dispatch_queue_create("dev.apploop.media.stream", DISPATCH_QUEUE_SERIAL);
            dispatch_async(queue, ^{ [self runPort:port greeting:greeting]; });
        } else {
            _error = @"invalid_stream_configuration";
        }
    }
    return self;
}

- (void)setWakeup:(dispatch_source_t)source forAudio:(BOOL)audio {
    @synchronized (self) {
        _wakeup[audio] = source;
    }
}

// Only the serial socket reader enqueues. Give the pump one short grace
// period per burst, outside the monitor it needs to take a packet. A stalled
// delegate must not block the video track for every packet in that burst.
- (void)waitForAudioSpace:(NSUInteger)length {
    for (;;) {
        dispatch_semaphore_t space;
        NSTimeInterval remaining;
        @synchronized (self) {
            if (!_wakeup[YES] ||
                (_audio.count < ALMaxAudioPackets && _audioBytes + length <= ALMaxPCMBytes)) {
                return;
            }
            NSTimeInterval time = now();
            if (!_audioBurstDeadline) {
                _audioBurstDeadline = time + audioBurstGrace;
            }
            remaining = _audioBurstDeadline - time;
            if (remaining <= 0) return;
            _audioSpace = space = dispatch_semaphore_create(0);
            dispatch_source_merge_data(_wakeup[YES], 1);
        }
        if (dispatch_semaphore_wait(space, dispatch_time(DISPATCH_TIME_NOW, (int64_t)(remaining * NSEC_PER_SEC)))) {
            @synchronized (self) {
                _audioSpace = nil;
            }
            return;
        }
    }
}

- (void)storeFrame:(NSData *)frame audio:(BOOL)audio {
    if (audio) [self waitForAudioSpace:frame.length];
    @synchronized (self) {
        _seen[audio] = YES;
        _counts[audio].received++;
        if (_wakeup[audio]) {
            dispatch_source_merge_data(_wakeup[audio], 1);
        }
        if (!audio) {
            if (_video) {
                _counts[NO].dropped++;
                _counts[NO].queueDropped++;
            }
            _video = frame;
            return;
        }

        while (_audio.count >= ALMaxAudioPackets || _audioBytes + frame.length > ALMaxPCMBytes) {
            _audioBytes -= _audio.firstObject.length;
            [_audio removeObjectAtIndex:0];
            _counts[YES].dropped++;
            _counts[YES].queueDropped++;
        }
        [_audio addObject:frame];
        _audioBytes += frame.length;
    }
}

- (BOOL)beginGeneration:(NSData *)data {
    const uint8_t *bytes = data.bytes;
    uint64_t connection = 0;
    for (NSUInteger i = 0; i < data.length; i++) {
        connection = (connection << 8) | bytes[i];
    }
    if (!connection || connection >= (1ULL << 53)) {
        return NO;
    }
    @synchronized (self) {
        if (connection == _counts[NO].connection) {
            return NO;
        }
        _generation++;
        _counts[NO] = (ALLiveCounts){.connection = connection};
        _counts[YES] = (ALLiveCounts){.connection = connection};
        _seen[NO] = _seen[YES] = NO;
        _video = nil;
        [_audio removeAllObjects];
        _audioBytes = 0;
        _audioBurstDeadline = 0;
    }
    return YES;
}

- (BOOL)consume:(const uint8_t *)bytes length:(NSUInteger)length {
    while (length) {
        if (_headerLength < ALHeaderBytes) {
            NSUInteger copied = MIN(length, ALHeaderBytes - _headerLength);
            memcpy(_header + _headerLength, bytes, copied);
            _headerLength += copied;
            bytes += copied;
            length -= copied;
            if (_headerLength < ALHeaderBytes) {
                continue;
            }
            uint32_t size = ((uint32_t)_header[1] << 24) | ((uint32_t)_header[2] << 16) |
                            ((uint32_t)_header[3] << 8) | _header[4];
            BOOL validVideo = _header[0] == 'V' && size == ALFrameBytes;
            BOOL validAudio = _header[0] == 'A' && size >= 2 && size <= ALMaxPCMBytes && size % 2 == 0;
            BOOL validGeneration = _header[0] == 'G' && size == sizeof(uint64_t);
            if (!validVideo && !validAudio && !validGeneration) {
                return NO;
            }
            _payload = [NSMutableData dataWithLength:size];
        }
        NSUInteger copied = MIN(length, _payload.length - _payloadLength);
        memcpy((uint8_t *)_payload.mutableBytes + _payloadLength, bytes, copied);
        _payloadLength += copied;
        bytes += copied;
        length -= copied;
        if (_payloadLength == _payload.length) {
            if (_header[0] == 'G') {
                if (![self beginGeneration:_payload]) {
                    return NO;
                }
            } else {
                [self storeFrame:_payload audio:_header[0] == 'A'];
            }
            _headerLength = _payloadLength = 0;
            _payload = nil;
        }
    }
    return YES;
}

- (NSString *)receiveFrames:(int)fd {
    uint8_t bytes[32768];
    NSTimeInterval deadline = 0;
    for (;;) {
        int result = waitSocket(fd, POLLIN, deadline);
        if (result <= 0) {
            return result == 0 ? @"stream_frame_timeout" : @"stream_read_failed";
        }
        ssize_t length = recv(fd, bytes, sizeof(bytes), 0);
        if (length == 0) {
            return @"stream_closed";
        }
        if (length < 0) {
            if (errno == EINTR || errno == EAGAIN || errno == EWOULDBLOCK) {
                continue;
            }
            return @"stream_read_failed";
        }

        @autoreleasepool {
            if (![self consume:bytes length:(NSUInteger)length]) {
                return @"invalid_stream_frame";
            }
        }
        // The deadline covers a whole packet, including a peer that drips
        // partial headers or payloads. A completed packet starts a new budget.
        if (!_headerLength) {
            deadline = 0;
        } else if (!deadline || (NSUInteger)length > _headerLength + _payloadLength) {
            deadline = now() + socketTimeout;
        }
    }
}

- (void)disconnectWithError:(NSString *)error {
    _headerLength = _payloadLength = 0;
    _payload = nil;
    @synchronized (self) {
        _connected = NO;
        _error = error;
        _generation++;
        _seen[NO] = _seen[YES] = NO;
        // A callback that was in flight belongs to the closed generation too.
        for (NSUInteger track = 0; track < 2; track++) {
            ALLiveCounts *counts = &_counts[track];
            NSUInteger outstanding = counts->received - counts->delivered - counts->dropped;
            counts->disconnectDropped += outstanding;
            counts->dropped += outstanding;
        }
        _video = nil;
        [_audio removeAllObjects];
        _audioBytes = 0;
        _audioBurstDeadline = 0;
    }
}

- (void)runPort:(uint16_t)port greeting:(NSData *)greeting {
    for (;;) {
        @autoreleasepool {
            int fd = socket(AF_INET, SOCK_STREAM, 0);
            int enabled = 1;
            NSString *error = @"stream_connect_failed";
            if (fd >= 0) {
                NSTimeInterval deadline = now() + socketTimeout;
                if (setsockopt(fd, SOL_SOCKET, SO_NOSIGPIPE, &enabled, sizeof(enabled)) == 0 &&
                    fcntl(fd, F_SETFL, O_NONBLOCK) == 0 && connectSocket(fd, port, deadline)) {
                    error = @"stream_handshake_failed";
                    if (writeGreeting(fd, greeting, deadline)) {
                        @synchronized (self) {
                            _connected = YES;
                            _error = nil;
                        }
                        error = [self receiveFrames:fd];
                    }
                }
                close(fd);
            }
            [self disconnectWithError:error];
        }
        usleep(250000);
    }
}

- (NSData *)takeFrameForAudio:(BOOL)audio generation:(NSUInteger *)generation {
    @synchronized (self) {
        *generation = _generation;
        if (!audio) {
            NSData *frame = _video;
            _video = nil;
            return frame;
        }
        NSData *frame = _audio.firstObject;
        if (frame) {
            _audioBytes -= frame.length;
            [_audio removeObjectAtIndex:0];
            if (_audio.count <= ALMaxAudioPackets / 2 && _audioBytes <= ALMaxPCMBytes / 2) {
                _audioBurstDeadline = 0;
            }
            if (_audioSpace) {
                dispatch_semaphore_signal(_audioSpace);
                _audioSpace = nil;
            }
        }
        return frame;
    }
}

- (BOOL)isCurrentGeneration:(NSUInteger)generation {
    @synchronized (self) {
        return _connected && _generation == generation;
    }
}

- (void)recordDeliveryForAudio:(BOOL)audio generation:(NSUInteger)generation sent:(BOOL)sent {
    @synchronized (self) {
        if (_generation == generation) {
            if (sent) {
                _counts[audio].delivered++;
            } else {
                _counts[audio].dropped++;
                _counts[audio].deliveryDropped++;
            }
        }
    }
}

- (NSString *)stateForAudio:(BOOL)audio counts:(ALLiveCounts *)counts error:(NSString **)error {
    @synchronized (self) {
        *counts = _counts[audio];
        *error = _error;
        if (!_connected) {
            return _error ? @"stream_disconnected" : @"waiting_for_stream";
        }
        return _seen[audio] ? @"live" : @"waiting_for_frames";
    }
}

@end
