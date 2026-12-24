package dev.horizon.voice;

import android.animation.TimeAnimator;
import android.animation.ValueAnimator;
import android.os.Build;
import android.util.Property;
import android.view.HapticFeedbackConstants;
import android.view.MotionEvent;
import android.view.View;

/**
 * Arc's motion system: interruptible physics springs on transform and alpha properties only, so the
 * work stays on cheap RenderNode updates. A spring that is retargeted keeps its current position and
 * velocity. With "Remove animations" or animator scale 0, every call jumps straight to its end state.
 */
final class ArcMotion {
    /** Spring presets. Stiffness is in 1/s² for a unit mass; damping is the damping ratio. */
    static final Spec SNAPPY = new Spec(1400f, .78f);
    static final Spec GENTLE = new Spec(320f, .92f);
    static final Spec BOUNCY = new Spec(520f, .52f);
    /** A sent message: quick, with just enough overshoot to land softly over a long travel. */
    static final Spec SEND = new Spec(480f, .74f);

    private ArcMotion() { }

    static boolean enabled() { return ValueAnimator.areAnimatorsEnabled(); }

    static final class Spec {
        final float stiffness;
        final float damping;
        Spec(float stiffness, float damping) {
            this.stiffness = stiffness;
            this.damping = Math.min(1f, damping);
        }
    }

    /** One damped spring driving one or more view properties to the same value. */
    static final class Spring implements TimeAnimator.TimeListener {
        private final View view;
        private final Property<View, Float>[] properties;
        private final float precision;
        private Spec spec = GENTLE;
        private final TimeAnimator clock = new TimeAnimator();
        private float target;
        private float startOffset;
        private float startVelocity;
        private float velocity;
        private Runnable onEnd;

        @SafeVarargs
        private Spring(View view, Property<View, Float>... properties) {
            this.view = view;
            this.properties = properties;
            Property<View, Float> first = properties[0];
            precision = first == View.ALPHA ? .003f
                    : first == View.SCALE_X || first == View.SCALE_Y ? .001f : .25f;
            clock.setTimeListener(this);
        }

        float value() { return properties[0].get(view); }
        boolean running() { return clock.isStarted(); }

        Spring spec(Spec value) { spec = value; return this; }

        Spring to(float value) { return to(value, velocity, null); }

        Spring to(float value, Runnable end) { return to(value, velocity, end); }

        /** Animates to {@code value}, starting with {@code initialVelocity} in units per second. */
        Spring to(float value, float initialVelocity, Runnable end) {
            onEnd = end;
            target = value;
            float current = value();
            if (!enabled() || !view.isAttachedToWindow()) {
                snap(value);
                return this;
            }
            startOffset = current - value;
            startVelocity = initialVelocity;
            if (Math.abs(startOffset) < precision && Math.abs(initialVelocity) < precision * 10) {
                snap(value);
                return this;
            }
            if (clock.isStarted()) clock.end();
            clock.start();
            return this;
        }

        /** Places the property at {@code value} with no motion, cancelling any running spring. */
        Spring snap(float value) {
            if (clock.isStarted()) clock.end();
            velocity = 0f;
            target = value;
            set(value);
            Runnable end = onEnd;
            onEnd = null;
            if (end != null) end.run();
            return this;
        }

        void cancel() {
            onEnd = null;
            velocity = 0f;
            if (clock.isStarted()) clock.end();
        }

        private void set(float value) {
            for (Property<View, Float> property : properties) property.set(view, value);
        }

        @Override public void onTimeUpdate(TimeAnimator animation, long totalTime, long deltaTime) {
            float t = totalTime / 1000f;
            float w = (float) Math.sqrt(spec.stiffness);
            float z = spec.damping;
            float x;
            float v;
            if (z >= .999f) {
                float a = startOffset;
                float b = startVelocity + w * startOffset;
                float decay = (float) Math.exp(-w * t);
                x = (a + b * t) * decay;
                v = (b - w * (a + b * t)) * decay;
            } else {
                float wd = w * (float) Math.sqrt(1f - z * z);
                float a = startOffset;
                float b = (startVelocity + z * w * startOffset) / wd;
                float decay = (float) Math.exp(-z * w * t);
                float cos = (float) Math.cos(wd * t);
                float sin = (float) Math.sin(wd * t);
                x = decay * (a * cos + b * sin);
                v = decay * (-z * w * (a * cos + b * sin) + (-a * wd * sin + b * wd * cos));
            }
            velocity = v;
            if (Math.abs(x) < precision && Math.abs(v) < precision * 10) {
                velocity = 0f;
                animation.end();
                set(target);
                Runnable end = onEnd;
                onEnd = null;
                if (end != null) end.run();
                return;
            }
            set(target + x);
        }
    }

    /** Returns the view's shared spring for a property, so later calls retarget instead of fighting. */
    @SuppressWarnings("unchecked")
    static Spring spring(View view, Property<View, Float> property) {
        int key = keyFor(property);
        Object existing = view.getTag(key);
        if (existing instanceof Spring) return (Spring) existing;
        Spring created = property == View.SCALE_X
                ? new Spring(view, View.SCALE_X, View.SCALE_Y)
                : new Spring(view, property);
        view.setTag(key, created);
        return created;
    }

    private static int keyFor(Property<View, Float> property) {
        if (property == View.SCALE_X) return R.id.arc_spring_scale;
        if (property == View.TRANSLATION_X) return R.id.arc_spring_tx;
        if (property == View.TRANSLATION_Y) return R.id.arc_spring_ty;
        if (property == View.ROTATION) return R.id.arc_spring_rotation;
        if (property == View.ALPHA) return R.id.arc_spring_alpha;
        throw new IllegalArgumentException("No spring slot for " + property.getName());
    }

    static Spring scale(View view) { return spring(view, View.SCALE_X); }
    static Spring alpha(View view) { return spring(view, View.ALPHA); }
    static Spring x(View view) { return spring(view, View.TRANSLATION_X); }
    static Spring y(View view) { return spring(view, View.TRANSLATION_Y); }
    static Spring rotation(View view) { return spring(view, View.ROTATION); }

    /** Springy press feedback and a light tap haptic. Never consumes the touch. */
    static void press(View view) {
        view.setStateListAnimator(null);
        view.setOnTouchListener((target, event) -> {
            switch (event.getActionMasked()) {
                case MotionEvent.ACTION_DOWN:
                    if (!target.isEnabled()) break;
                    scale(target).spec(SNAPPY).to(.92f);
                    target.performHapticFeedback(HapticFeedbackConstants.KEYBOARD_TAP);
                    break;
                case MotionEvent.ACTION_UP:
                case MotionEvent.ACTION_CANCEL:
                    scale(target).spec(BOUNCY).to(1f);
                    break;
                default:
                    break;
            }
            return false;
        });
    }

    static void confirmHaptic(View view) {
        view.performHapticFeedback(Build.VERSION.SDK_INT >= 30
                ? HapticFeedbackConstants.CONFIRM : HapticFeedbackConstants.VIRTUAL_KEY);
    }

    static void tickHaptic(View view) {
        view.performHapticFeedback(HapticFeedbackConstants.CLOCK_TICK);
    }

    /** Fades and slides a view in from {@code dy} pixels below, with a slight scale-up. */
    static void enter(View view, float dy, int ignoredDurationMs) {
        enterFrom(view, 0f, dy, .97f, GENTLE, 0);
    }

    /** Springs a view in from an offset, scale and transparency, after {@code delayMs}. */
    static void enterFrom(View view, float dx, float dy, float fromScale, Spec spec, long delayMs) {
        Spring a = alpha(view), sx = scale(view), tx = x(view), ty = y(view);
        if (!enabled()) {
            a.snap(1f); sx.snap(1f); tx.snap(0f); ty.snap(0f);
            return;
        }
        a.cancel(); sx.cancel(); tx.cancel(); ty.cancel();
        view.setAlpha(0f);
        view.setScaleX(fromScale);
        view.setScaleY(fromScale);
        view.setTranslationX(dx);
        view.setTranslationY(dy);
        Runnable go = () -> {
            a.spec(GENTLE).to(1f);
            sx.spec(spec).to(1f);
            tx.spec(spec).to(0f);
            ty.spec(spec).to(0f);
        };
        // Springs need an attached view; a freshly added view attaches before its first frame.
        if (delayMs > 0 || !view.isAttachedToWindow()) view.postOnAnimationDelayed(go, delayMs);
        else go.run();
    }

    /** Shows or hides a view; visibility changes at once so layout and tests see the real state. */
    static void show(View view, boolean visible, float dy) {
        int next = visible ? View.VISIBLE : View.GONE;
        if (view.getVisibility() == next) return;
        view.setVisibility(next);
        if (visible) enterFrom(view, 0f, dy, .96f, GENTLE, 0);
    }

    /** Slides a page in horizontally: from the right when {@code forward}, else from the left. */
    static void slideIn(View view, boolean forward) {
        float distance = view.getResources().getDisplayMetrics().density * 56f;
        enterFrom(view, forward ? distance : -distance, 0f, .985f, GENTLE, 0);
    }

    /** A short impulse that throws the view and lets a bouncy spring pull it back. */
    static void kick(View view, float vx, float vy) {
        if (!enabled()) return;
        x(view).spec(BOUNCY).to(0f, vx, null);
        y(view).spec(BOUNCY).to(0f, vy, null);
    }

    /** Spins an icon button into its new icon: {@code swap} runs at once, then it rotates into place. */
    static void spinSwap(View view, boolean clockwise, Runnable swap) {
        swap.run();
        if (!enabled()) return;
        view.setRotation(clockwise ? -150f : 150f);
        rotation(view).spec(BOUNCY).to(0f);
        view.setScaleX(.7f);
        view.setScaleY(.7f);
        scale(view).spec(BOUNCY).to(1f);
    }

    /** Morph-in for an icon that replaces another in the same spot. */
    static void popIn(View view, boolean clockwise) {
        view.setAlpha(1f);
        if (!enabled()) {
            view.setScaleX(1f); view.setScaleY(1f); view.setRotation(0f);
            return;
        }
        view.setScaleX(.45f);
        view.setScaleY(.45f);
        view.setRotation(clockwise ? -90f : 90f);
        scale(view).spec(BOUNCY).to(1f);
        rotation(view).spec(BOUNCY).to(0f);
    }
}
