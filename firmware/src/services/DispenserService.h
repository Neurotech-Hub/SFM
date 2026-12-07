#pragma once

#include <Arduino.h>
#include <AccelStepper.h>
#include "ServiceTypes.h"
#include "../hardware/SFMPins.h"

namespace sfm {

// ---------------------------------------------------------------------------
// Tunable defaults (override before begin() via setters)
// ---------------------------------------------------------------------------
// 28BYJ-48 half-step ≈ 4096 steps/rev.
// The load position sensor is not the drop height: M2 descends kDefaultGrabSteps
// further before M1 turns, and the raise is measured from that drop position.
constexpr float    kDefaultMotorSpeed      = 500.0f; // steps/s
// M1 runs at half the commanded speed: a slower wheel drops one pellet at a
// time and gives the plate time to settle before the load confirm window.
constexpr float    kDefaultFeedSpeedScale  = 0.5f;   // M1 speed = motorSpeed_ * this
// M1 run-pause pattern (same idea as StepperMotorTest continuous mode): run a
// short burst, pause so pellets can settle, repeat until the pellet sensor
// asserts or the feed budget expires. Avoids stacking pellets on the plate.
constexpr long     kDefaultFeedBurstSteps  = 500;
constexpr uint32_t kDefaultFeedPauseMs     = 1000;
// Approach budget. Worst case is an approach that starts from a seek-away taken
// at presentation height: (kDefaultRaiseSteps - kDefaultGrabSteps) +
// kDefaultSeekAwaySteps ≈ 2100 steps. 2048 left almost no margin for that path.
constexpr long     kDefaultLowerSteps      = 3072;   // max approach budget toward load position
constexpr long     kDefaultSeekAwaySteps   = 800;    // M2 up cap to clear load sensor (stop early when clear)
constexpr long     kDefaultGrabSteps       = 350;    // M2 down past load sensor to drop position
constexpr long     kDefaultRaiseSteps      = 1650;   // M2 up travel from the drop position
constexpr uint32_t kDefaultLowerTimeoutMs  = 8000;   // M2 lower / seek-away
constexpr uint32_t kDefaultFeedTimeoutMs   = 60000;  // M1 pellet load (60 s)
constexpr uint32_t kDefaultRaiseTimeoutMs  = 8000;   // M2 raise (step target)

// Delivery / jam / warning timers
constexpr uint32_t kPelletLoadConfirmMs    = 2000;   // pellet sensor held during Loading → OnPlate
// Long enough that a mouse nudging the pellet out of the beam (it then rolls
// back) is not a take. 200 ms produced false takes; see PelletReturned below.
constexpr uint32_t kPelletTakenConfirmMs   = 1000;   // pellet sensor clear while Loaded → PelletTaken
// After a take, a pellet held in the beam this long on the raised plate is the
// same pellet put back (nothing else can feed it while Idle) → PelletReturned.
constexpr uint32_t kPelletReturnConfirmMs  = 500;
constexpr uint32_t kPelletLostMs           = 500;    // pellet sensor clear during raise → retract / reload
constexpr uint32_t kLoadClearOnRaiseMs     = 5000;   // load sensor must clear after raise start
constexpr uint32_t kDomeOpenWarnMs         = 30000;  // dome open → DomeOpenWarning
// Below this fraction of raiseSteps_ a dome opening or a lost pellet retracts
// the plate. At or above it, a lost pellet with the dome open is a take.
constexpr uint32_t kRaiseCommitPct         = 80;
// Dome must stay closed this long before a raise starts or resumes.
constexpr uint32_t kDomeCloseSettleMs      = 500;
// After a retract, the plate is home and the beam may still be clear because
// the pellet was nudged aside. Wait this long, motors off, and raise instead
// of reloading if the beam blocks again. A reload that still has to run is
// abnormal — the base station logs a warning when PelletReload follows.
constexpr uint32_t kPelletReloadRecheckMs  = 1000;
// Automatic reloads of one dispense before Fault/PelletLost.
constexpr uint8_t  kMaxPelletReloads       = 3;

// ---------------------------------------------------------------------------
class DispenserService {
public:
    DispenserService();

    ServiceStatus begin();
    void update();

    // Start a dispense cycle from Idle or Loaded.
    // Occupancy is checked first: occupied → FeedSkipped (+ raise if needed).
    bool dispense();

    // Same motion as dispense(), but M1 never runs: holds at the drop position
    // until a peer node raises (see notifyPeerRaise), then raises to an empty
    // Presented. Occupancy is checked first, same as dispense() — an occupied
    // plate is presented normally (FeedSkipped), never silently re-presented
    // as empty.
    bool dispenseNoFeed();

    // Tell this node that a peer just started raising its plate. Only a no-feed
    // cycle acts on it: the empty plate then rises within one CAN frame time of
    // the fed one, instead of guessing the fed arm's variable load duration.
    void notifyPeerRaise();

    // Recover from any phase: de-energise, return to Idle. Clears sticky Fault.
    void recover();

    DispenseState state() const { return state_; }
    uint32_t      pelletCount() const { return pelletCount_; }
    uint32_t      takenCount() const { return takenCount_; }
    DispenseEvent takeEvent();

    // Latched with the last PelletReload event (reason = PelletReloadReason).
    uint8_t lastReloadReason() const { return lastReloadReason_; }
    uint8_t lastReloadAttempt() const { return lastReloadAttempt_; }

    ServiceStatus faultCode() const { return lastFault_; }

    // Context latched with the last DomeOpened / PelletTaken event.
    bool lastDomeOpenedWithPellet() const { return lastDomeOpenedWithPellet_; }
    bool lastTakenWithDomeOpen() const { return lastTakenWithDomeOpen_; }
    // Latched with the last FeedSkipped: true when the occupied plate was
    // already at the top and is presenting now (no motion, no Loaded follows).
    bool lastSkipPresented() const { return lastSkipPresented_; }

    // Sensors: pellet/load-position beam break = pin LOW; dome open = pin HIGH.
    bool pelletOnPlate() const { return pg1State_; }
    bool atLoadPosition() const { return pg2State_; }
    bool domeOpen() const { return pg3State_; }

    void setMotorSpeed(float stepsPerSec) {
        motorSpeed_ = stepsPerSec;
        motor1_.setMaxSpeed(motorSpeed_ * 2.0f);
        motor2_.setMaxSpeed(motorSpeed_ * 2.0f);
    }
    void setFeedSpeedScale(float scale)       { feedSpeedScale_ = scale; }
    void setFeedBurstSteps(long steps)        { feedBurstSteps_ = steps; }
    void setFeedPauseMs(uint32_t ms)          { feedPauseMs_ = ms; }
    void setLowerSteps(long steps)            { lowerSteps_ = steps; }
    void setSeekAwaySteps(long steps)         { seekAwaySteps_ = steps; }
    void setGrabSteps(long steps)             { grabSteps_ = steps; }
    void setRaiseSteps(long steps)            { raiseSteps_ = steps; }
    void setLowerTimeoutMs(uint32_t ms)       { lowerTimeoutMs_ = ms; }
    void setFeedTimeoutMs(uint32_t ms)        { feedTimeoutMs_ = ms; }
    void setRaiseTimeoutMs(uint32_t ms)       { raiseTimeoutMs_ = ms; }

    void setMotionTimeoutMs(uint32_t ms) {
        lowerTimeoutMs_ = feedTimeoutMs_ = raiseTimeoutMs_ = ms;
    }

private:
    AccelStepper motor1_;
    AccelStepper motor2_;

    DispenseState state_;
    static constexpr uint8_t kEventQueueCap = 4;
    DispenseEvent eventQ_[kEventQueueCap];
    uint8_t       eventHead_;
    uint8_t       eventTail_;
    uint8_t       eventCount_;
    uint32_t      pelletCount_;
    uint32_t      takenCount_;
    ServiceStatus lastFault_;

    uint32_t motionStartMs_;
    long     motor2Target_;
    bool     pg3WasOpen_;
    bool     grabPhase_; // Lowering sub-phase: descending past load sensor to drop position
    bool     noFeed_;    // this cycle runs the motion but never turns M1
    bool     skipFeed_;  // occupied plate: home to the drop position, then raise (M1 off)
    // Latched when a peer node starts raising. Set regardless of the current
    // phase — an occupied fed node raises almost immediately, before this node
    // has finished lowering — and consumed only by Dwelling.
    bool     peerRaiseSeen_;

    // M2 travel is measured against the position latched at each phase start,
    // never by re-zeroing the stepper mid-motion: AccelStepper derives the coil
    // pattern from currentPosition() & 0x7, so setCurrentPosition() on a moving
    // motor jumps the commutation phase and the actuator loses steps.
    long     phaseStartPos_; // M2 position at the start of the current phase

    // True when the actuator is at or below the load sensor, where a downward
    // approach can never find the load sensor. The sensor cannot answer this: at the drop
    // position the flag has already passed out of the beam and reads clear.
    bool     belowLoad_;
    bool     approachRetried_; // one seek-away retry per dispense cycle
    // Seeking exit: when true, stop as soon as the load sensor clears (or at
    // seekAwaySteps_). Used when seek starts on an asserted load sensor.
    bool     seekUntilClear_;
    // Plate is known to be below the load sensor (beam already clear). Seek
    // up until the beam breaks and then clears, still capped at seekAwaySteps_.
    bool     seekBreakThenClear_;
    bool     seekSawBreak_;

    // Drop position is the raw PG2 break edge minus grabSteps_. A raise always
    // starts from this absolute stepper position. Unknown after boot, fault,
    // and recover — the next cycle re-homes and latches it again.
    long     dropPos_;
    bool     dropPosKnown_;
    long     edgePos_;       // stepper position at the raw PG2 break
    bool     edgeLatched_;
    bool     pg2RawRose_;    // raw PG2 clear→broken this tick
    bool     pg2RawFell_;    // raw PG2 broken→clear this tick

    // This raise: saw the load beam assert, then saw it clear (plate is above).
    bool     raiseSawBeam_;
    bool     raiseLeftBeam_;
    bool     raiseDomeOpen_; // debounced dome state already observed this raise
    bool     retractRelatch_; // retract started above the sensor; re-home on the way down
    bool     earlyTaken_;    // pellet taken at/after the commit point; finish the raise
    bool     pelletLostDuringRaise_;
    // Armed only while DomeHold is waiting to see whether a pellet rolls
    // back onto the plate before a reload feed starts.
    bool     reloadRecheckArmed_;
    uint32_t reloadRecheckStartMs_;
    uint8_t  reloadCount_;
    uint8_t  lastReloadReason_;
    uint8_t  lastReloadAttempt_;

    uint32_t raiseStartMs_;
    uint32_t pg3OpenSinceMs_;
    uint32_t pg3ClosedSinceMs_; // millis() when the dome last closed; 0 while open
    uint32_t pelletClearSinceMs_; // pellet sensor clear timer (Raising or Loaded)
    uint32_t pelletSeenSinceMs_;  // pellet sensor held timer during Loading (0 = not seen)
    bool     domeWarnLatched_;
    bool     lastDomeOpenedWithPellet_;
    bool     lastTakenWithDomeOpen_;
    bool     lastSkipPresented_;
    // A take was reported for the pellet on this (raised) plate; if the pellet
    // shows up again while Idle it is the same one put back → PelletReturned.
    bool     takeMayReturn_;
    // The pellet now on the plate already produced a PelletTaken once; its
    // real take must not count again (takenCount_ stays monotonic, no double).
    bool     pelletReturned_;
    uint32_t returnSeenSinceMs_;  // pellet sensor held timer while Idle after a take

    float    motorSpeed_;
    float    feedSpeedScale_;
    long     feedBurstSteps_;
    uint32_t feedPauseMs_;
    long     feedBurstLeft_;      // steps remaining in the current M1 burst
    uint32_t feedPauseUntilMs_;   // non-zero while paused between bursts
    long     lowerSteps_;
    long     seekAwaySteps_;
    long     grabSteps_;
    long     raiseSteps_;
    uint32_t lowerTimeoutMs_;
    uint32_t feedTimeoutMs_;
    uint32_t raiseTimeoutMs_;

    bool     pg1State_, pg2State_, pg3State_;
    bool     pg1Raw_, pg2Raw_, pg3Raw_;
    uint32_t pg1LastChangeMs_, pg2LastChangeMs_, pg3LastChangeMs_;

    void updatePhotogates();
    void checkDomeOpenWarning();
    void setState(DispenseState next);
    void setEvent(DispenseEvent ev);
    void haltMotors();
    void faultNow(ServiceStatus code);
    bool phaseTimedOut(uint32_t timeoutMs) const;

    void startSeekAwayFromPg2(bool untilClear);
    void startSeekBreakThenClear();
    void startApproachPg2();
    void startGrabDescent();
    void requestRaise();
    void beginRaiseOrReload();
    void startRaise();
    void startRetract(bool pelletLost);
    bool domeSettled() const;
    void armReturnWatch();
    void updateReturnedPellet();
    bool eventQueueHasRoom() const;
    long raiseCommitSteps() const;
    void startFeed();
    void beginFeedBurst();
    void stopFeedMotor();
    void updateFeedMotor();
    void startDwell();
    void beginLoweringPhase();
    void beginOccupiedDispense();
};

} // namespace sfm
