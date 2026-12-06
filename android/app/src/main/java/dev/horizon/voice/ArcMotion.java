package dev.horizon.voice;

import android.animation.ObjectAnimator;
import android.animation.StateListAnimator;
import android.animation.ValueAnimator;
import android.view.View;
import android.view.animation.PathInterpolator;

/** Small, interruptible transitions. Static states remain usable with animator scale set to zero. */
final class ArcMotion {
    private static final PathInterpolator EASE = new PathInterpolator(.2f, 0f, 0f, 1f);

    private ArcMotion() { }

    static void press(View view) {
        StateListAnimator states = new StateListAnimator();
        states.addState(new int[]{android.R.attr.state_enabled, android.R.attr.state_pressed}, scale(view, .95f, 85));
        states.addState(new int[]{}, scale(view, 1f, 150));
        view.setStateListAnimator(states);
    }

    private static ObjectAnimator scale(View view, float value, int duration) {
        ObjectAnimator motion = ObjectAnimator.ofPropertyValuesHolder(view,
                android.animation.PropertyValuesHolder.ofFloat(View.SCALE_X, value),
                android.animation.PropertyValuesHolder.ofFloat(View.SCALE_Y, value));
        motion.setDuration(duration);
        motion.setInterpolator(EASE);
        return motion;
    }

    static void enter(View view, float distance, int duration) {
        view.animate().cancel();
        view.setAlpha(1f);
        if (distance != 0f) view.setTranslationY(0);
        if (!ValueAnimator.areAnimatorsEnabled() || !view.isAttachedToWindow()) return;
        view.setAlpha(.35f);
        android.view.ViewPropertyAnimator animation = view.animate().alpha(1f);
        if (distance != 0f) {
            view.setTranslationY(distance);
            animation.translationY(0);
        }
        animation.setDuration(duration).setInterpolator(EASE).start();
    }

    static void show(View view, boolean visible, float distance) {
        int next = visible ? View.VISIBLE : View.GONE;
        if (view.getVisibility() == next) return;
        view.animate().cancel();
        view.setVisibility(next);
        if (visible) enter(view, distance, 180);
    }
}
