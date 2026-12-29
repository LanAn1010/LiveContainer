//
//  LCGuestOrientationBridge.h
//  LiveContainer
//
//  Multitask guest orientation bridge, adapted from Gnoix
//  (oilycn/Gnoix, AGPL-3.0, same license as LiveContainer).
//  Guest apps request landscape through the hooks in
//  TweakLoader/UIKit+GuestHooks.m; requests arrive here as
//  an App Group file plus a Darwin notification, and this
//  state machine rotates the host, temporarily fullscreening
//  the requesting window and peer-locking the others to
//  portrait until the guest asks for portrait again.
//

#import <UIKit/UIKit.h>

@class DecoratedAppSceneViewController;

API_AVAILABLE(ios(16.0))
@interface LCGuestOrientationBridge : NSObject
+ (instancetype)shared;
- (void)registerWindow:(DecoratedAppSceneViewController *)window dataUUID:(NSString *)dataUUID;
- (void)unregisterWindow:(DecoratedAppSceneViewController *)window;
// Window is leaving the stage (minimize / home / close / PiP):
// restore portrait and shrink a temporary fullscreen window
// back to its floating frame so LC never stays landscape.
- (void)windowWillLeaveStage:(DecoratedAppSceneViewController *)window;
- (void)windowDidComeToFront:(DecoratedAppSceneViewController *)window;
- (void)windowDidToggleMaximizedManually:(DecoratedAppSceneViewController *)window;
@end
