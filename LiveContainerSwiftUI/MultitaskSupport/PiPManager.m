//
//  PiPManager.m
//  LiveContainer
//
//  Created by s s on 2025/6/3.
//
#include "PiPManager.h"
#include "AppSceneViewController.h"
#include "DecoratedAppSceneViewController.h"
#import "LCGuestOrientationBridge.h"
#include "../../LiveContainer/utils.h"

API_AVAILABLE(ios(16.0))
@interface PiPManager()
@property(nonatomic, strong) UIView *pipVideoCallContentView;
@property(nonatomic, strong) AVPictureInPictureVideoCallViewController *pipVideoCallViewController;
@property(nonatomic, strong) AVPictureInPictureController *pipController;
@property(nonatomic) AppSceneViewController* displayingVC;
// YES from startPiPWithVC: until PiP is up, fails, or
// is stopped: isPictureInPictureActive stays NO for
// the whole start, and state checks (the app page's
// long-press menu hiding its PiP item) must already
// count the app as in PiP while it is starting.
@property(nonatomic) BOOL pipStarting;
@property(nonatomic) CGSize pipPreferredContentSize;
@end


@implementation PiPManager
API_AVAILABLE(ios(16.0))
static PiPManager* sharedInstance = nil;

+ (instancetype)shared {
    if(!sharedInstance)
        sharedInstance = [[self alloc] init];
    return sharedInstance;
}

+ (instancetype)existingShared {
    return sharedInstance;
}

- (DecoratedAppSceneViewController *)displayingDecoratedVC {
    return (id)self.displayingVC.delegate;
}

- (BOOL)isPiP {
    return self.pipStarting || self.pipController.isPictureInPictureActive;
}

- (BOOL)isPiPWithVC:(AppSceneViewController*)vc {
    return self.isPiP && self.displayingVC == vc;
}

- (BOOL)isPiPWithDecoratedVC:(UIViewController*)vc {
    return self.isPiP && self.displayingDecoratedVC == vc;
}

- (instancetype)init {
    NSError* error = nil;
    [[AVAudioSession sharedInstance] setCategory:AVAudioSessionCategoryPlayback error:&error];
    [[AVAudioSession sharedInstance] setActive:YES withOptions:1 error:&error];
    return self;
}

- (void)startPiPWithVC:(AppSceneViewController*)vc {
    // Capture the guest's current (possibly landscape) size for
    // the PiP frame before restoring portrait, or PiP starts
    // with a portrait box and black bars.
    self.pipPreferredContentSize = vc.view.bounds.size;
    // PiP must not leave LC landscape or the window temporarily
    // fullscreen; restore before the PiP content takes over.
    if (vc.delegate) [[LCGuestOrientationBridge shared] windowWillLeaveStage:(DecoratedAppSceneViewController *)vc.delegate];
    BOOL wasActive = self.pipController.isPictureInPictureActive;
    [self.pipController stopPictureInPicture];
    if(self.displayingVC) {
        [self.displayingDecoratedVC unminimizeWindowPiP];
        [self pictureInPictureControllerDidStopPictureInPicture:self.pipController];
    }
    // Drop the old controller now: its real stop
    // callbacks still arrive later, and the identity
    // checks in the delegate methods below ignore
    // them instead of letting them clear the new
    // start's pipStarting or un-minimize the new app.
    self.pipController = nil;
    // Record the target now, not in the delayed block:
    // the app counts as in PiP from this moment, so a
    // long press during the start no longer offers PiP
    // for it again.
    self.displayingVC = vc;
    self.pipStarting = YES;
    dispatch_after(dispatch_time(DISPATCH_TIME_NOW, (int64_t)(wasActive * 0.3 * NSEC_PER_SEC)), dispatch_get_main_queue(), ^{
        // Stopped (or superseded) while waiting: the
        // delayed start must not resurrect PiP.
        if(!self.pipStarting || self.displayingVC != vc) {
            return;
        }
        self.displayingVC = vc;
        self.pipVideoCallViewController = [AVPictureInPictureVideoCallViewController new];
        self.pipVideoCallViewController.preferredContentSize = CGSizeEqualToSize(self.pipPreferredContentSize, CGSizeZero) ? vc.view.bounds.size : self.pipPreferredContentSize;
        if(vc.usesHostingControllerAPI) {
            self.pipVideoCallContentView = [[UIView alloc] initWithFrame:self.pipVideoCallViewController.view.bounds];
            //self.pipVideoCallContentView.autoresizingMask = UIViewAutoresizingFlexibleWidth | UIViewAutoresizingFlexibleHeight;
            self.pipVideoCallContentView.layer.anchorPoint = CGPointMake(0, 0);
            self.pipVideoCallContentView.layer.position = CGPointMake(0, 0);
            [self.pipVideoCallViewController.view addSubview:self.pipVideoCallContentView];
        } else {
            self.pipVideoCallContentView = vc.contentView;
        }
        AVPictureInPictureControllerContentSource* contentSource =  [[AVPictureInPictureControllerContentSource alloc] initWithActiveVideoCallSourceView:vc.view contentViewController:self.pipVideoCallViewController];
        self.pipController = [[AVPictureInPictureController alloc] initWithContentSource:contentSource];
        self.pipController.canStartPictureInPictureAutomaticallyFromInline = YES;
        self.pipController.delegate = self;
        [self.pipController setValue:@1 forKey:@"controlsStyle"];
        dispatch_after(dispatch_time(DISPATCH_TIME_NOW, (int64_t)(0.3 * NSEC_PER_SEC)), dispatch_get_main_queue(), ^{
            if(!self.pipStarting || self.displayingVC != vc) {
                return;
            }
            [self.pipController startPictureInPicture];
        });
    });

}

- (void)stopPiP {
    // Also cancels a start still in its delayed blocks
    // above: they re-check pipStarting before firing.
    self.pipStarting = NO;
    [self.pipController stopPictureInPicture];
}

// PIP delegate
- (void)pictureInPictureControllerWillStartPictureInPicture:(AVPictureInPictureController *)pictureInPictureController {
    [self.displayingDecoratedVC minimizeWindowPiP];
    if(self.displayingVC.usesHostingControllerAPI) {
        self.pipVideoCallContentView.frame = CGRectMake(0, 0, self.displayingVC.view.bounds.size.width, self.displayingVC.view.bounds.size.height);
        self.pipVideoCallViewController.additionalSafeAreaInsets = self.displayingVC.view.safeAreaInsets;
        [self.pipVideoCallContentView addSubview:self.displayingVC.contentView];
    } else {
        self.displayingVC.contentView.frame = CGRectMake(0, 0, self.displayingVC.view.bounds.size.width, self.displayingVC.view.bounds.size.height);
    }
    [self.pipVideoCallViewController.view addSubview:self.pipVideoCallContentView];
    [self.pipVideoCallViewController.view.layer addObserver:self
                                forKeyPath:@"bounds"
                                   options:NSKeyValueObservingOptionNew
                                   context:NULL];
    self.pipVideoCallViewController.preferredContentSize = self.displayingVC.view.bounds.size;
    [self.displayingVC setBackgroundNotificationEnabled:false];
    self.displayingVC.shouldIgnoreSceneUpdates = YES;
}



- (void)pictureInPictureControllerDidStartPictureInPicture:(AVPictureInPictureController *)pictureInPictureController {
    if(pictureInPictureController == self.pipController) {
        self.pipStarting = NO;
    }
}

- (void)pictureInPictureControllerWillStopPictureInPicture:(AVPictureInPictureController *)pictureInPictureController {
    // A previous controller's late callback (switching
    // PiP to another app) must not touch the new app.
    if(pictureInPictureController != self.pipController) {
        return;
    }
    self.displayingVC.shouldIgnoreSceneUpdates = NO;
    [self.displayingDecoratedVC unminimizeWindowPiP];
}

- (void)pictureInPictureControllerDidStopPictureInPicture:(AVPictureInPictureController *)pictureInPictureController {
    if(pictureInPictureController != self.pipController) {
        return;
    }
    self.pipStarting = NO;
    [self.displayingVC.view insertSubview:self.displayingVC.contentView atIndex:0];
    [self.displayingVC setBackgroundNotificationEnabled:true];
    // resize if needed (eg orientation differs)
    [self.displayingDecoratedVC updateVerticalConstraints];

    self.pipVideoCallContentView.transform = CGAffineTransformIdentity;
    NSNumber *autoEndPiP = [NSUserDefaults.lcSharedDefaults objectForKey:@"LCAutoEndPiP"];
    if(autoEndPiP ? autoEndPiP.boolValue : YES) {
        self.pipController = nil;
        self.pipVideoCallViewController = nil;
    }
    // FIXME: HostingController path causes a tiny flicker during transition to and from PiP.
}

- (void)pictureInPictureController:(AVPictureInPictureController *)pictureInPictureController failedToStartPictureInPictureWithError:(NSError *)error {
    NSLog(@"%@", error.description);
    if(pictureInPictureController == self.pipController) {
        // Clear the starting flag (and restore the
        // window if willStart already minimized it),
        // or the app would count as in PiP forever.
        [self.displayingDecoratedVC unminimizeWindowPiP];
        [self pictureInPictureControllerDidStopPictureInPicture:pictureInPictureController];
    }
}

- (void)observeValueForKeyPath:(NSString*)keyPath ofObject:(NSObject*)object change:(NSDictionary<NSString *,id> *) change context:(void *) context {
    CGRect rect = [change[@"new"] CGRectValue];
    CGFloat scale = self.displayingVC.usesHostingControllerAPI ? self.displayingVC.scaleRatio : 1;
    CGAffineTransform transform1 = CGAffineTransformScale(CGAffineTransformIdentity, rect.size.width / self.displayingVC.contentView.bounds.size.width/scale,rect.size.height /self.displayingVC.contentView.bounds.size.height/scale);
    self.pipVideoCallContentView.transform = transform1;
}

@end
