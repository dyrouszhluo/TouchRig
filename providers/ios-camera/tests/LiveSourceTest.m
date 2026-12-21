#import "../LiveSource.h"
#import "../FrameSource.h"

#import <arpa/inet.h>
#import <assert.h>
#import <poll.h>
#import <sys/socket.h>
#import <unistd.h>

static NSString *const token = @"0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef";

static void waitUntil(BOOL (^condition)(void)) {
    for (NSUInteger i = 0; i < 500; i++) {
        @autoreleasepool {
            if (condition()) {
                return;
            }
        }
        usleep(10000);
    }
    assert(!"timed out waiting for live source");
}

static void writeBytes(int fd, const void *payload, size_t length) {
    const uint8_t *bytes = payload;
    while (length) {
        ssize_t count = send(fd, bytes, length, 0);
        assert(count > 0);
        bytes += count;
        length -= (size_t)count;
    }
}

static int acceptGreeting(int listener) {
    struct pollfd socket = {.fd = listener, .events = POLLIN};
    assert(poll(&socket, 1, 5000) == 1);
    int fd = accept(listener, NULL, NULL);
    assert(fd >= 0);
    struct timeval timeout = {.tv_sec = 5};
    assert(setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &timeout, sizeof(timeout)) == 0);
    assert(setsockopt(fd, SOL_SOCKET, SO_SNDTIMEO, &timeout, sizeof(timeout)) == 0);
    NSData *expected = [[NSString stringWithFormat:@"APPLOOP/2 %@\n", token] dataUsingEncoding:NSASCIIStringEncoding];
    NSMutableData *actual = [NSMutableData dataWithLength:expected.length];
    NSUInteger offset = 0;
    while (offset < actual.length) {
        ssize_t count = recv(fd, (uint8_t *)actual.mutableBytes + offset, actual.length - offset, 0);
        assert(count > 0);
        offset += (NSUInteger)count;
    }
    assert([actual isEqualToData:expected]);
    return fd;
}

static void appendHeader(NSMutableData *wire, uint8_t type, uint32_t length) {
    uint32_t bigEndianLength = htonl(length);
    [wire appendBytes:&type length:1];
    [wire appendBytes:&bigEndianLength length:4];
}

static void appendFrame(NSMutableData *wire, uint8_t type, NSData *data) {
    appendHeader(wire, type, (uint32_t)data.length);
    [wire appendData:data];
}

static void appendGeneration(NSMutableData *wire, uint8_t connection) {
    const uint8_t identifier[8] = {0, 0, 0, 0, 0, 0, 0, connection};
    appendFrame(wire, 'G', [NSData dataWithBytes:identifier length:sizeof(identifier)]);
}

static NSData *take(ALLiveSource *source, BOOL audio, NSUInteger *generation) {
    return [source takeFrameForAudio:audio generation:generation];
}

static ALLiveCounts counts(ALLiveSource *source, BOOL audio) {
    ALLiveCounts result;
    NSString *error;
    [source stateForAudio:audio counts:&result error:&error];
    return result;
}

static int listenOnLoopback(NSString **port) {
    int listener = socket(AF_INET, SOCK_STREAM, 0);
    assert(listener >= 0);
    struct sockaddr_in address = {
        .sin_len = sizeof(address), .sin_family = AF_INET,
        .sin_addr.s_addr = htonl(INADDR_LOOPBACK),
    };
    assert(bind(listener, (struct sockaddr *)&address, sizeof(address)) == 0);
    socklen_t addressLength = sizeof(address);
    assert(getsockname(listener, (struct sockaddr *)&address, &addressLength) == 0);
    assert(listen(listener, 4) == 0);
    *port = [NSString stringWithFormat:@"%u", ntohs(address.sin_port)];
    return listener;
}

static void assertInvalidConfiguration(NSDictionary<NSString *, NSString *> *environment) {
    ALLiveSource *source = [[ALLiveSource alloc] initWithEnvironment:environment];
    assert(source);
    ALLiveCounts ignored;
    NSString *error;
    [source stateForAudio:YES counts:&ignored error:&error];
    assert([error isEqual:@"invalid_stream_configuration"]);
}

static void testEnvironment(NSString *runtimePort) {
    NSDictionary *runtime = @{@"APPLOOP_STREAM_PORT": runtimePort, @"APPLOOP_STREAM_KEY": token};
    assert([[ALLiveSource alloc] initWithEnvironment:@{}] == nil);
    assert([[ALLiveSource alloc] initWithEnvironment:runtime] == nil);
    NSMutableDictionary *mixed = [runtime mutableCopy];
    mixed[@"APPLOOP_STREAM_TOKEN"] = token;
    assert([[ALLiveSource alloc] initWithEnvironment:mixed] == nil);
    mixed[@"APPLOOP_STREAM_KEY"] = @"";
    assert([[ALLiveSource alloc] initWithEnvironment:mixed] == nil);

    NSMutableDictionary *collision = [runtime mutableCopy];
    collision[@"APPLOOP_MEDIA_PORT"] = runtimePort;
    collision[@"APPLOOP_MEDIA_TOKEN"] = token;
    assertInvalidConfiguration(collision);
    collision[@"APPLOOP_STREAM_PORT"] = [@"00000" stringByAppendingString:runtimePort];
    assertInvalidConfiguration(collision);

    NSString *legacyPort;
    int legacyListener = listenOnLoopback(&legacyPort);
    NSMutableDictionary *legacy = [@{@"APPLOOP_STREAM_PORT": legacyPort, @"APPLOOP_STREAM_TOKEN": token} mutableCopy];
    for (NSDictionary *media in @[
        @{@"APPLOOP_MEDIA_PORT": legacyPort},
        @{@"APPLOOP_MEDIA_TOKEN": token},
        @{@"APPLOOP_MEDIA_PORT": @"", @"APPLOOP_MEDIA_TOKEN": token},
        @{@"APPLOOP_MEDIA_PORT": @"0", @"APPLOOP_MEDIA_TOKEN": token},
        @{@"APPLOOP_MEDIA_PORT": @"65536", @"APPLOOP_MEDIA_TOKEN": token},
        @{@"APPLOOP_MEDIA_PORT": @"1x", @"APPLOOP_MEDIA_TOKEN": token},
        @{@"APPLOOP_MEDIA_PORT": legacyPort, @"APPLOOP_MEDIA_TOKEN": token.uppercaseString},
        @{@"APPLOOP_MEDIA_PORT": legacyPort, @"APPLOOP_MEDIA_TOKEN": @"short"},
    ]) {
        NSMutableDictionary *environment = [legacy mutableCopy];
        [environment addEntriesFromDictionary:media];
        assertInvalidConfiguration(environment);
    }
    struct pollfd socket = {.fd = legacyListener, .events = POLLIN};
    assert(poll(&socket, 1, 0) == 0);
    assert([[ALLiveSource alloc] initWithEnvironment:legacy]);
    int fd = acceptGreeting(legacyListener);
    close(legacyListener);
    close(fd);
}

int main(void) {
    @autoreleasepool {
        NSString *runtimePort;
        int runtimeListener = listenOnLoopback(&runtimePort);

        NSString *port;
        int listener = listenOnLoopback(&port);
        ALLiveSource *source = [[ALLiveSource alloc] initWithEnvironment:@{
            @"APPLOOP_MEDIA_PORT": port,
            @"APPLOOP_MEDIA_TOKEN": token,
            @"APPLOOP_STREAM_PORT": runtimePort,
            @"APPLOOP_STREAM_KEY": @"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
            @"APPLOOP_STREAM_TOKEN": @"bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
        }];
        dispatch_queue_t mediaQueue = dispatch_queue_create("test.live.media", DISPATCH_QUEUE_SERIAL);
        dispatch_source_t signal = dispatch_source_create(DISPATCH_SOURCE_TYPE_DATA_ADD, 0, 0, mediaQueue);
        dispatch_semaphore_t wake = dispatch_semaphore_create(0);
        dispatch_source_set_event_handler(signal, ^{ dispatch_semaphore_signal(wake); });
        dispatch_resume(signal);
        [source setWakeup:signal forAudio:YES];
        int fd = acceptGreeting(listener);

        NSMutableData *batch = [NSMutableData data];
        NSMutableData *video = [NSMutableData dataWithLength:ALFrameBytes];
        appendFrame(batch, 'V', video);
        ((uint8_t *)video.mutableBytes)[0] = 0xb7;
        appendFrame(batch, 'V', video);
        for (uint8_t i = 0; i < 54; i++) {
            uint8_t pcm[2] = {i, 0xff};
            appendFrame(batch, 'A', [NSData dataWithBytes:pcm length:sizeof(pcm)]);
        }
        const uint8_t *bytes = batch.bytes;
        writeBytes(fd, bytes, 2);
        usleep(50000);
        assert(counts(source, NO).received == 0);
        writeBytes(fd, bytes + 2, 17);
        usleep(50000);
        assert(counts(source, NO).received == 0);
        assert(dispatch_semaphore_wait(wake, DISPATCH_TIME_NOW) != 0);
        writeBytes(fd, bytes + 19, batch.length - 19);
        assert(dispatch_semaphore_wait(wake, dispatch_time(DISPATCH_TIME_NOW, 2 * NSEC_PER_SEC)) == 0);
        waitUntil(^BOOL { return counts(source, YES).received == 54; });
        assert(counts(source, NO).received == 2 && counts(source, NO).dropped == 1);
        assert(counts(source, YES).dropped == 4);
        assert(counts(source, YES).queueDropped == 4);
        assert(counts(source, NO).queueDropped == 1);

        NSUInteger generation;
        assert([take(source, NO, &generation) isEqualToData:video]);
        assert(take(source, NO, &generation) == nil);
        assert([source isCurrentGeneration:generation]);
        NSData *firstPCM = take(source, YES, &generation);
        assert(firstPCM.length == 2 && ((const uint8_t *)firstPCM.bytes)[0] == 4);
        NSUInteger oldGeneration = generation;

        close(fd);
        fd = acceptGreeting(listener);
        assert(![source isCurrentGeneration:oldGeneration]);
        assert(take(source, YES, &generation) == nil);
        assert(counts(source, YES).dropped == 54);
        assert(counts(source, YES).disconnectDropped == 50);
        assert(counts(source, NO).disconnectDropped == 1);

        batch.length = 0;
        appendFrame(batch, 'A', [NSMutableData dataWithLength:32000]);
        appendFrame(batch, 'A', [NSMutableData dataWithLength:2]);
        writeBytes(fd, batch.bytes, batch.length);
        waitUntil(^BOOL { return counts(source, YES).received == 56; });
        assert(counts(source, YES).dropped == 55);
        assert(counts(source, YES).queueDropped == 5);
        assert(take(source, YES, &generation).length == 2);

        batch.length = 0;
        appendHeader(batch, 'A', 3);
        writeBytes(fd, batch.bytes, batch.length);
        waitUntil(^BOOL {
            ALLiveCounts ignored;
            NSString *error;
            [source stateForAudio:YES counts:&ignored error:&error];
            return [error isEqual:@"invalid_stream_frame"];
        });
        close(fd);
        fd = acceptGreeting(listener);

        writeBytes(fd, "V", 1);
        waitUntil(^BOOL {
            ALLiveCounts ignored;
            NSString *error;
            [source stateForAudio:NO counts:&ignored error:&error];
            return [error isEqual:@"stream_frame_timeout"];
        });
        close(fd);
        fd = acceptGreeting(listener);

        batch.length = 0;
        appendFrame(batch, 'V', video);
        writeBytes(fd, batch.bytes, batch.length);
        waitUntil(^BOOL { return counts(source, NO).received == 3; });
        assert([take(source, NO, &generation) isEqualToData:video]);

        batch.length = 0;
        appendGeneration(batch, 42);
        appendFrame(batch, 'A', [NSMutableData dataWithLength:2]);
        appendFrame(batch, 'A', [NSMutableData dataWithLength:4]);
        writeBytes(fd, batch.bytes, batch.length);
        waitUntil(^BOOL { return counts(source, YES).received == 2 && counts(source, YES).connection == 42; });
        assert(counts(source, NO).received == 0);
        assert(take(source, YES, &oldGeneration).length == 2);
        [source recordDeliveryForAudio:YES generation:oldGeneration sent:YES];
        assert(counts(source, YES).delivered == 1);

        batch.length = 0;
        appendGeneration(batch, 43);
        appendFrame(batch, 'A', [NSMutableData dataWithLength:6]);
        writeBytes(fd, batch.bytes, batch.length);
        waitUntil(^BOOL { return counts(source, YES).received == 1 && counts(source, YES).connection == 43; });
        assert(![source isCurrentGeneration:oldGeneration]);
        [source recordDeliveryForAudio:YES generation:oldGeneration sent:YES];
        assert(counts(source, YES).delivered == 0);
        assert(counts(source, YES).dropped == 0);
        assert(take(source, YES, &generation).length == 6);
        [source recordDeliveryForAudio:YES generation:generation sent:NO];
        assert(counts(source, YES).dropped == 1);
        assert(counts(source, YES).deliveryDropped == 1);

        // An active consumer can briefly lag a socket burst. Hold a full
        // second of PCM, then drain it concurrently with the remaining input.
        batch.length = 0;
        appendGeneration(batch, 44);
        for (uint8_t i = 0; i < 66; i++) {
            NSMutableData *pcm = [NSMutableData dataWithLength:640];
            ((uint8_t *)pcm.mutableBytes)[0] = i;
            appendFrame(batch, 'A', pcm);
        }
        writeBytes(fd, batch.bytes, batch.length);
        waitUntil(^BOOL { return counts(source, YES).connection == 44 && counts(source, YES).received >= 50; });
        usleep(20000);
        assert(counts(source, YES).received == 50);
        for (uint8_t i = 0; i < 66; i++) {
            waitUntil(^BOOL { return counts(source, YES).received > i; });
            NSData *packet = take(source, YES, &generation);
            assert(packet.length == 640 && ((const uint8_t *)packet.bytes)[0] == i);
            [source recordDeliveryForAudio:YES generation:generation sent:YES];
        }
        assert(counts(source, YES).delivered == 66 && counts(source, YES).dropped == 0);
        assert(take(source, YES, &generation) == nil);
        testEnvironment(runtimePort);
        close(fd);
        close(listener);
        struct pollfd runtimeSocket = {.fd = runtimeListener, .events = POLLIN};
        assert(poll(&runtimeSocket, 1, 0) == 0);
        close(runtimeListener);
        puts("PASS media configuration, loopback greeting, split frames, bounded pressure, stale data, and reconnect");
    }
}
