//
//  LCGuestOrientationBridge.m
//  LiveContainer
//
//  Adapted from Gnoix's multitask orientation state machine
//  (oilycn/Gnoix GnoixMultitaskOverlayController+Orientation,
//  AGPL-3.0) to LC's DecoratedAppSceneViewController windows.
//

#import "LCGuestOrientationBridge.h"
#import "DecoratedAppSceneViewController.h"
#import "AppSceneViewController.h"
#import "PiPManager.h"
#import "LCSharedUtils.h"
#import "../../LiveContainer/utils.h"

// Per-window bridge state, keyed by dataUUID.
@interface LCGuestOrientationEntry : NSObject
@property(nonatomic, weak) DecoratedAppSceneViewController *window;
@property(nonatomic, copy) NSString *dataUUID;
@property(nonatomic) UIInterfaceOrientation preferredOrientation; // Unknown = follow host
@property(nonatomic) BOOL temporaryFullscreen;
@property(nonatomic) NSTimeInterval lastHandledTimestamp;
@property(nonatomic) UIInterfaceOrientation pendingOrientation;
@property(nonatomic) BOOL eitherSide; // guest allows both landscape sides
@property(nonatomic) BOOL pendingEitherSide;
@end
@implementation LCGuestOrientationEntry
@end

@interface LCGuestOrientationBridge ()
@property(nonatomic) NSMutableDictionary<NSString *, LCGuestOrientationEntry *> *entries;
@property(nonatomic) UIInterfaceOrientationMask hostMask; // 0 = free
@property(nonatomic) UIInterfaceOrientation landscapeSide;
@property(nonatomic) BOOL restoringPortrait;
@property(nonatomic) NSInteger restoreGeneration;
@property(nonatomic) BOOL wasPhysicallyLandscape;
@property(nonatomic) NSTimeInterval lastEnterTime;
@property(nonatomic) NSTimeInterval lastExitTime;
@property(nonatomic) BOOL didEnterBackground;
@property(nonatomic) NSInteger portraitExitGeneration;
- (void)handleDarwinNotificationForDataUUID:(NSString *)dataUUID;
- (void)replayPendingForEntry:(LCGuestOrientationEntry *)entry;
@end

static void LCGuestOrientationDarwinCallback(CFNotificationCenterRef center, void *observer,
                                             CFStringRef name, const void *object, CFDictionaryRef userInfo) {
    NSString *dataUUID = (__bridge NSString *)observer;
    dispatch_async(dispatch_get_main_queue(), ^{
        [[LCGuestOrientationBridge shared] handleDarwinNotificationForDataUUID:dataUUID];
    });
}

@implementation LCGuestOrientationBridge

+ (instancetype)shared {
    static LCGuestOrientationBridge *instance;
    static dispatch_once_t once;
    dispatch_once(&once, ^{ instance = [[self alloc] init]; });
    return instance;
}

- (instancetype)init {
    self = [super init];
    _entries = [NSMutableDictionary dictionary];
    _landscapeSide = UIInterfaceOrientationLandscapeRight;
    [UIDevice.currentDevice beginGeneratingDeviceOrientationNotifications];
    [NSNotificationCenter.defaultCenter addObserver:self
                                           selector:@selector(physicalOrientationChanged)
                                               name:UIDeviceOrientationDidChangeNotification
                                             object:nil];
    [NSNotificationCenter.defaultCenter addObserver:self
                                           selector:@selector(appDidEnterBackground)
                                               name:UIApplicationDidEnterBackgroundNotification
                                             object:nil];
    [NSNotificationCenter.defaultCenter addObserver:self
                                           selector:@selector(appDidBecomeActive)
                                               name:UIApplicationDidBecomeActiveNotification
                                             object:nil];
    return self;
}

#pragma mark - Channel

+ (NSString *)controlKeyForDataUUID:(NSString *)dataUUID {
    return [dataUUID stringByReplacingOccurrencesOfString:@"/" withString:@"_"];
}

+ (NSString *)orientationFilePathForDataUUID:(NSString *)dataUUID {
    NSURL *group = LCSharedUtils.appGroupPath;
    if (!group) return nil;
    NSString *dir = [[group.path stringByAppendingPathComponent:@"LiveContainer"]
                     stringByAppendingPathComponent:@"MultitaskControl"];
    return [dir stringByAppendingPathComponent:
            [[self controlKeyForDataUUID:dataUUID] stringByAppendingString:@".orientation"]];
}

+ (NSString *)notificationNameForDataUUID:(NSString *)dataUUID {
    return [@"com.kdt.livecontainer.multitask.orientation."
            stringByAppendingString:[self controlKeyForDataUUID:dataUUID]];
}

- (void)registerWindow:(DecoratedAppSceneViewController *)window dataUUID:(NSString *)dataUUID {
    if (!window || !dataUUID.length) return;
    LCGuestOrientationEntry *entry = self.entries[dataUUID];
    if (!entry) {
        entry = [[LCGuestOrientationEntry alloc] init];
        entry.dataUUID = dataUUID;
        entry.preferredOrientation = UIInterfaceOrientationUnknown;
        self.entries[dataUUID] = entry;
        // Observer pointer is the retained key string; entries live
        // as long as the window is registered.
        CFNotificationCenterAddObserver(CFNotificationCenterGetDarwinNotifyCenter(),
                                        (__bridge const void *)entry.dataUUID,
                                        LCGuestOrientationDarwinCallback,
                                        (__bridge CFStringRef)[[self class] notificationNameForDataUUID:dataUUID],
                                        NULL,
                                        CFNotificationSuspensionBehaviorDeliverImmediately);
    }
    if (entry.window != window) {
        entry.preferredOrientation = UIInterfaceOrientationUnknown;
        entry.temporaryFullscreen = NO;
        entry.pendingOrientation = UIInterfaceOrientationUnknown;
        entry.eitherSide = NO;
        entry.pendingEitherSide = NO;
        entry.lastHandledTimestamp = 0;
    }
    entry.window = window;
    // A window created while the host is landscape for another
    // guest starts peer-locked to portrait (Gnoix behaviour).
    if (self.hostMask == UIInterfaceOrientationMaskLandscape &&
        entry.preferredOrientation == UIInterfaceOrientationUnknown) {
        [self setPeerLocked:YES forEntry:entry];
    }
}

- (void)unregisterWindow:(DecoratedAppSceneViewController *)window {
    LCGuestOrientationEntry *entry = [self entryForWindow:window];
    if (!entry) return;
    [self windowWillLeaveStage:window];
    CFNotificationCenterRemoveObserver(CFNotificationCenterGetDarwinNotifyCenter(),
                                       (__bridge const void *)entry.dataUUID,
                                       (__bridge CFStringRef)[[self class] notificationNameForDataUUID:entry.dataUUID],
                                       NULL);
    NSString *path = [[self class] orientationFilePathForDataUUID:entry.dataUUID];
    if (path) [NSFileManager.defaultManager removeItemAtPath:path error:nil];
    [self.entries removeObjectForKey:entry.dataUUID];
}

- (LCGuestOrientationEntry *)entryForWindow:(DecoratedAppSceneViewController *)window {
    for (LCGuestOrientationEntry *entry in self.entries.allValues) {
        if (entry.window == window) return entry;
    }
    return nil;
}

- (void)handleDarwinNotificationForDataUUID:(NSString *)dataUUID {
    LCGuestOrientationEntry *entry = self.entries[dataUUID];
    if (!entry || !entry.window) return;
    NSString *path = [[self class] orientationFilePathForDataUUID:dataUUID];
    NSDictionary *dict = path ? [NSDictionary dictionaryWithContentsOfFile:path] : nil;
    // Consume immediately so a stale request never replays.
    if (path) [NSFileManager.defaultManager removeItemAtPath:path error:nil];
    if (![dict isKindOfClass:NSDictionary.class]) return;
    NSNumber *orientationNum = dict[@"orientation"];
    NSNumber *timestampNum = dict[@"timestamp"];
    if (![orientationNum isKindOfClass:NSNumber.class] ||
        ![timestampNum isKindOfClass:NSNumber.class]) return;
    if (timestampNum.doubleValue <= entry.lastHandledTimestamp + 0.0001) return;
    entry.lastHandledTimestamp = timestampNum.doubleValue;
    UIInterfaceOrientation orientation = orientationNum.integerValue;
    if (orientation != UIInterfaceOrientationPortrait &&
        orientation != UIInterfaceOrientationPortraitUpsideDown &&
        orientation != UIInterfaceOrientationLandscapeLeft &&
        orientation != UIInterfaceOrientationLandscapeRight) return;
    BOOL eitherSide = [dict[@"eitherSide"] boolValue] &&
                      UIInterfaceOrientationIsLandscape(orientation);
    if (UIApplication.sharedApplication.applicationState != UIApplicationStateActive) {
        entry.pendingOrientation = orientation;
        entry.pendingEitherSide = eitherSide;
        return;
    }
    [self handleRequest:orientation eitherSide:eitherSide forEntry:entry];
}

#pragma mark - Focus

// Front window = visible window with the highest z-order in the
// shared hosting view (same rule as MultitaskDockManager).
- (DecoratedAppSceneViewController *)frontWindow {
    DecoratedAppSceneViewController *best = nil;
    NSInteger bestZ = -1;
    for (LCGuestOrientationEntry *entry in self.entries.allValues) {
        UIView *view = entry.window.view;
        if (!view || view.hidden || view.alpha < 0.1 || !view.superview) continue;
        NSInteger z = [view.superview.subviews indexOfObject:view];
        if (z > bestZ) { bestZ = z; best = entry.window; }
    }
    return best;
}

- (BOOL)anyOtherLandscapeGuest:(LCGuestOrientationEntry *)excluding {
    for (LCGuestOrientationEntry *entry in self.entries.allValues) {
        if (entry == excluding) continue;
        UIView *view = entry.window.view;
        if (!view || view.hidden) continue;
        if ([PiPManager.existingShared isPiPWithVC:entry.window.appSceneVC]) continue;
        if (UIInterfaceOrientationIsLandscape(entry.preferredOrientation) &&
            (entry.window.isMaximized || entry.temporaryFullscreen)) return YES;
    }
    return NO;
}

#pragma mark - Peer lock

- (void)setPeerLocked:(BOOL)locked forEntry:(LCGuestOrientationEntry *)entry {
    entry.window.peerOrientationLocked = locked;
    entry.window.appSceneVC.peerOrientationLocked = locked;
    [entry.window.appSceneVC updateFrameWithSettingsBlock:nil];
}

- (void)unlockAllPeers {
    for (LCGuestOrientationEntry *entry in self.entries.allValues) {
        if (entry.window.peerOrientationLocked) {
            [self setPeerLocked:NO forEntry:entry];
            if (!UIInterfaceOrientationIsLandscape(entry.preferredOrientation)) {
                entry.preferredOrientation = UIInterfaceOrientationUnknown;
            }
        }
    }
}

#pragma mark - Host rotation

- (UIWindowScene *)hostWindowScene {
    for (UIScene *scene in UIApplication.sharedApplication.connectedScenes) {
        if ([scene isKindOfClass:UIWindowScene.class] &&
            scene.activationState == UISceneActivationStateForegroundActive) {
            return (UIWindowScene *)scene;
        }
    }
    return nil;
}

- (BOOL)isWideCanvas {
    UIWindowScene *scene = [self hostWindowScene];
    if (!scene) return NO;
    CGSize size = scene.coordinateSpace.bounds.size;
    return MIN(size.width, size.height) >= 600;
}

// mask 0 = free rotation; restorePortrait asks the system to
// swing back to portrait on phones first (Gnoix applyHostOrientationMask).
- (void)applyHostMask:(UIInterfaceOrientationMask)mask
      restorePortrait:(BOOL)restorePortrait
     preferredSide:(UIInterfaceOrientation)side {
    NSInteger generation = ++self.restoreGeneration;
    self.hostMask = mask;
    if (mask == UIInterfaceOrientationMaskLandscape) {
        self.restoringPortrait = NO;
        if (UIInterfaceOrientationIsLandscape(side)) self.landscapeSide = side;
    } else {
        self.restoringPortrait = restorePortrait && ![self isWideCanvas];
    }
    UIWindowScene *scene = [self hostWindowScene];
    if (!scene) return;
    for (UIWindow *window in scene.windows) {
        [window.rootViewController setNeedsUpdateOfSupportedInterfaceOrientations];
    }
    UIInterfaceOrientationMask target;
    if (mask == UIInterfaceOrientationMaskLandscape) {
        target = (self.landscapeSide == UIInterfaceOrientationLandscapeLeft)
            ? UIInterfaceOrientationMaskLandscapeLeft
            : UIInterfaceOrientationMaskLandscapeRight;
    } else if (mask != 0) {
        target = mask;
    } else if (self.restoringPortrait) {
        target = UIInterfaceOrientationMaskPortrait;
    } else {
        target = [self isWideCanvas] ? UIInterfaceOrientationMaskAll
                                     : UIInterfaceOrientationMaskAllButUpsideDown;
    }
    if (@available(iOS 16.0, *)) {
        UIWindowSceneGeometryPreferencesIOS *prefs =
            [[UIWindowSceneGeometryPreferencesIOS alloc] initWithInterfaceOrientations:target];
        [scene requestGeometryUpdateWithPreferences:prefs errorHandler:^(NSError *error) {
            NSLog(@"[GuestOrientation] geometry update failed: %@", error);
        }];
    } else {
        [UIViewController attemptRotationToDeviceOrientation];
    }
    if (self.restoringPortrait) {
        dispatch_after(dispatch_time(DISPATCH_TIME_NOW, (int64_t)(0.35 * NSEC_PER_SEC)),
                       dispatch_get_main_queue(), ^{
            if (self.restoreGeneration == generation && self.hostMask == 0) {
                self.restoringPortrait = NO;
            }
        });
    }
}

#pragma mark - Requests

- (void)handleRequest:(UIInterfaceOrientation)orientation eitherSide:(BOOL)eitherSide forEntry:(LCGuestOrientationEntry *)entry {
    DecoratedAppSceneViewController *window = entry.window;
    if (!window) return;
    // Only the front guest (or the one already temporarily
    // fullscreen) may rotate the host. Anything else is kept
    // pending and replayed when the window comes to front,
    // PiP ends, or the app returns to foreground — the guest
    // will not re-report a direction it already sent.
    if (window.view.hidden ||
        ([self frontWindow] != window && !entry.temporaryFullscreen) ||
        [PiPManager.existingShared isPiPWithVC:window.appSceneVC]) {
        entry.pendingOrientation = orientation;
        entry.pendingEitherSide = eitherSide;
        return;
    }
    entry.pendingOrientation = UIInterfaceOrientationUnknown;
    entry.pendingEitherSide = NO;

    NSTimeInterval now = CFAbsoluteTimeGetCurrent();
    if (UIInterfaceOrientationIsLandscape(orientation)) {
        self.portraitExitGeneration++; // a landscape request cancels a pending portrait exit
        // Guest allows both sides: pick from how the phone is
        // physically held; held upright, keep the last side used.
        if (eitherSide) {
            UIDeviceOrientation device = UIDevice.currentDevice.orientation;
            if (UIDeviceOrientationIsLandscape(device)) {
                orientation = (device == UIDeviceOrientationLandscapeRight)
                    ? UIInterfaceOrientationLandscapeLeft
                    : UIInterfaceOrientationLandscapeRight;
                self.wasPhysicallyLandscape = YES;
            } else {
                orientation = self.landscapeSide;
            }
        }
        // Anti-flap: rebound right after an exit, and duplicate
        // enter requests from players double-firing.
        if (self.restoringPortrait || now - self.lastExitTime < 0.8) {
            entry.pendingOrientation = orientation;
            entry.pendingEitherSide = eitherSide;
            dispatch_after(dispatch_time(DISPATCH_TIME_NOW, (int64_t)(0.85 * NSEC_PER_SEC)),
                           dispatch_get_main_queue(), ^{ [self replayPendingForEntry:entry]; });
            return;
        }
        // Same side again may still carry a new either-side
        // allowance; record it so a later flip can follow.
        if (entry.preferredOrientation == orientation) entry.eitherSide = eitherSide;
        if (now - self.lastEnterTime < 0.45 &&
            entry.preferredOrientation == orientation) return;
        if (self.hostMask == UIInterfaceOrientationMaskLandscape &&
            window.isMaximized && entry.preferredOrientation == orientation) return;
        self.lastEnterTime = now;
        entry.preferredOrientation = orientation;
        entry.eitherSide = eitherSide;
        [self setPeerLocked:NO forEntry:entry];
        entry.preferredOrientation = orientation;
        for (LCGuestOrientationEntry *other in self.entries.allValues) {
            if (other != entry && other.window) [self setPeerLocked:YES forEntry:other];
        }
        if (!window.isMaximized) {
            // Floating window: temporarily fullscreen; the saved
            // originalFrame is the floating frame to shrink back to.
            entry.temporaryFullscreen = YES;
            [window maximizeWindow];
        }
        [window.view.superview bringSubviewToFront:window.view];
        if (eitherSide && self.wasPhysicallyLandscape && !entry.temporaryFullscreen) {
            // Already physically landscape and fullscreen: hand
            // rotation back to the system so turning the phone
            // upright exits naturally.
            if (self.hostMask == UIInterfaceOrientationMaskLandscape) {
                [self applyHostMask:0 restorePortrait:NO preferredSide:orientation];
            }
        } else {
            [self applyHostMask:UIInterfaceOrientationMaskLandscape
                restorePortrait:NO preferredSide:orientation];
        }
    } else {
        [self exitLandscapeForEntry:entry restoreWindow:YES];
    }
}

// Guest asked for portrait, or the window is leaving the stage.
- (void)exitLandscapeForEntry:(LCGuestOrientationEntry *)entry restoreWindow:(BOOL)restoreWindow {
    DecoratedAppSceneViewController *window = entry.window;
    BOOL wasLandscape = UIInterfaceOrientationIsLandscape(entry.preferredOrientation);
    if (!entry.temporaryFullscreen && !wasLandscape &&
        self.hostMask != UIInterfaceOrientationMaskLandscape) {
        entry.preferredOrientation = UIInterfaceOrientationPortrait;
        return;
    }
    self.lastExitTime = CFAbsoluteTimeGetCurrent();
    entry.preferredOrientation = UIInterfaceOrientationPortrait;
    if (![self anyOtherLandscapeGuest:entry]) {
        [self unlockAllPeers];
        [self applyHostMask:0 restorePortrait:YES preferredSide:UIInterfaceOrientationUnknown];
    } else {
        // Host stays landscape for another guest: lock this
        // window to portrait so its content is not laid out
        // sideways in a landscape host.
        [self setPeerLocked:YES forEntry:entry];
    }
    if (entry.temporaryFullscreen) {
        entry.temporaryFullscreen = NO;
        if (restoreWindow && window.isMaximized) {
            // Shrink back to the saved floating frame. The host
            // is swinging to portrait at the same time; the
            // windowed-frame clamp uses normalized coordinates,
            // so it lands correctly in either orientation.
            [window maximizeWindow];
        }
    }
    entry.preferredOrientation = UIInterfaceOrientationUnknown;
    entry.eitherSide = NO;
}

- (void)windowDidToggleMaximizedManually:(DecoratedAppSceneViewController *)window {
    LCGuestOrientationEntry *entry = [self entryForWindow:window];
    if (!entry || !entry.temporaryFullscreen) return;
    // User shrank the temporary fullscreen window by hand:
    // treat it as leaving landscape, guest wish stays pending.
    entry.temporaryFullscreen = NO;
    UIInterfaceOrientation wish = entry.preferredOrientation;
    entry.preferredOrientation = UIInterfaceOrientationPortrait;
    self.lastExitTime = CFAbsoluteTimeGetCurrent();
    if (![self anyOtherLandscapeGuest:entry]) {
        [self unlockAllPeers];
        [self applyHostMask:0 restorePortrait:YES preferredSide:UIInterfaceOrientationUnknown];
    }
    entry.pendingOrientation = UIInterfaceOrientationIsLandscape(wish)
        ? wish : UIInterfaceOrientationLandscapeRight;
    entry.pendingEitherSide = entry.eitherSide;
    entry.preferredOrientation = UIInterfaceOrientationUnknown;
}

- (void)windowWillLeaveStage:(DecoratedAppSceneViewController *)window {
    LCGuestOrientationEntry *entry = [self entryForWindow:window];
    if (!entry) return;
    // PiP / minimize / home / close: LC must not stay landscape,
    // and a temporary fullscreen window returns as floating.
    if (entry.temporaryFullscreen ||
        UIInterfaceOrientationIsLandscape(entry.preferredOrientation)) {
        UIInterfaceOrientation wish = entry.preferredOrientation;
        BOOL wishEitherSide = entry.eitherSide;
        [self exitLandscapeForEntry:entry restoreWindow:YES];
        // Guest still thinks it is landscape; replay on return.
        entry.pendingOrientation = UIInterfaceOrientationIsLandscape(wish)
            ? wish : UIInterfaceOrientationLandscapeRight;
        entry.pendingEitherSide = wishEitherSide;
    } else if (self.hostMask == UIInterfaceOrientationMaskLandscape &&
               ![self anyOtherLandscapeGuest:entry]) {
        [self unlockAllPeers];
        [self applyHostMask:0 restorePortrait:YES preferredSide:UIInterfaceOrientationUnknown];
    }
}

- (void)replayPendingForEntry:(LCGuestOrientationEntry *)entry {
    if (entry.pendingOrientation == UIInterfaceOrientationUnknown) return;
    if (!entry.window || entry.window.view.hidden) return;
    if ([PiPManager.existingShared isPiPWithVC:entry.window.appSceneVC]) return;
    UIInterfaceOrientation orientation = entry.pendingOrientation;
    BOOL eitherSide = entry.pendingEitherSide;
    entry.pendingOrientation = UIInterfaceOrientationUnknown;
    entry.pendingEitherSide = NO;
    [self handleRequest:orientation eitherSide:eitherSide forEntry:entry];
}

- (void)windowDidComeToFront:(DecoratedAppSceneViewController *)window {
    LCGuestOrientationEntry *entry = [self entryForWindow:window];
    if (entry) [self replayPendingForEntry:entry];
}

#pragma mark - Physical rotation & lifecycle

- (void)physicalOrientationChanged {
    if (UIApplication.sharedApplication.applicationState != UIApplicationStateActive) return;
    UIDeviceOrientation device = UIDevice.currentDevice.orientation;
    if (UIDeviceOrientationIsLandscape(device)) {
        self.wasPhysicallyLandscape = YES;
        self.portraitExitGeneration++; // cancel a pending portrait exit
        if (self.hostMask == UIInterfaceOrientationMaskLandscape) {
            // Flip 180 degrees while locked landscape: follow,
            // but only for a guest that allows both sides.
            UIInterfaceOrientation side = (device == UIDeviceOrientationLandscapeRight)
                ? UIInterfaceOrientationLandscapeLeft
                : UIInterfaceOrientationLandscapeRight;
            BOOL followsFlip = NO;
            for (LCGuestOrientationEntry *entry in self.entries.allValues) {
                if (entry.eitherSide &&
                    UIInterfaceOrientationIsLandscape(entry.preferredOrientation) &&
                    !entry.window.view.hidden) {
                    entry.preferredOrientation = side;
                    followsFlip = YES;
                }
            }
            if (followsFlip && side != self.landscapeSide) {
                [self applyHostMask:UIInterfaceOrientationMaskLandscape
                    restorePortrait:NO preferredSide:side];
            }
        }
        return;
    }
    // Only a real portrait after a real physical landscape exits;
    // face-up/down jitter must not kill a software landscape.
    // Debounced: flipping 180 degrees passes through portrait,
    // and exiting on that transient reading is what stopped
    // the flip from ever reaching the other side.
    if (device != UIDeviceOrientationPortrait || !self.wasPhysicallyLandscape) return;
    NSInteger generation = ++self.portraitExitGeneration;
    dispatch_after(dispatch_time(DISPATCH_TIME_NOW, (int64_t)(0.6 * NSEC_PER_SEC)),
                   dispatch_get_main_queue(), ^{
        if (self.portraitExitGeneration != generation) return;
        if (UIDevice.currentDevice.orientation != UIDeviceOrientationPortrait) return;
        self.wasPhysicallyLandscape = NO;
        BOOL anyLandscape = self.hostMask == UIInterfaceOrientationMaskLandscape;
        for (LCGuestOrientationEntry *entry in self.entries.allValues) {
            if (entry.temporaryFullscreen ||
                UIInterfaceOrientationIsLandscape(entry.preferredOrientation)) {
                anyLandscape = YES;
                if (!entry.window.view.hidden &&
                    ![PiPManager.existingShared isPiPWithVC:entry.window.appSceneVC]) {
                    [self exitLandscapeForEntry:entry restoreWindow:YES];
                }
            }
        }
        if (anyLandscape && self.hostMask == UIInterfaceOrientationMaskLandscape) {
            [self unlockAllPeers];
            [self applyHostMask:0 restorePortrait:YES preferredSide:UIInterfaceOrientationUnknown];
        }
    });
}

- (void)appDidEnterBackground {
    self.didEnterBackground = YES;
}

- (void)appDidBecomeActive {
    if (!self.didEnterBackground) return;
    self.didEnterBackground = NO;
    if ([self isWideCanvas]) return;
    if (UIDeviceOrientationIsLandscape(UIDevice.currentDevice.orientation)) return;
    // Self-heal: host stuck landscape with no visible landscape
    // guest (e.g. PiP took over while backgrounded).
    BOOL hasLandscapeGuest = NO;
    for (LCGuestOrientationEntry *entry in self.entries.allValues) {
        if (!entry.window.view.hidden &&
            UIInterfaceOrientationIsLandscape(entry.preferredOrientation)) {
            hasLandscapeGuest = YES;
        }
    }
    for (LCGuestOrientationEntry *entry in self.entries.allValues) {
        [self replayPendingForEntry:entry];
    }
    if (!hasLandscapeGuest && self.hostMask == UIInterfaceOrientationMaskLandscape) {
        [self unlockAllPeers];
        [self applyHostMask:0 restorePortrait:YES preferredSide:UIInterfaceOrientationUnknown];
    }
}

@end
