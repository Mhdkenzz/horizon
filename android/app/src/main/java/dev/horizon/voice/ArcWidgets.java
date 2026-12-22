package dev.horizon.voice;

import android.content.Context;
import android.graphics.Canvas;
import android.graphics.LinearGradient;
import android.graphics.Matrix;
import android.graphics.Paint;
import android.graphics.Shader;
import android.os.SystemClock;
import android.text.Layout;
import android.text.format.DateUtils;
import android.view.Gravity;
import android.view.MotionEvent;
import android.view.VelocityTracker;
import android.view.View;
import android.view.ViewConfiguration;
import android.widget.FrameLayout;
import android.widget.ImageView;
import android.widget.LinearLayout;
import android.widget.TextView;

/** Small custom views behind Arc's chat motion. */
final class ArcWidgets {
    private ArcWidgets() { }

    /** Three dots that bounce in a wave while Arc is working on a reply. */
    static final class ThinkingDots extends View {
        private final Paint dot = new Paint(Paint.ANTI_ALIAS_FLAG);
        private final float density;

        ThinkingDots(Context context, int color) {
            super(context);
            density = context.getResources().getDisplayMetrics().density;
            dot.setColor(color);
            setContentDescription("Arc is responding");
        }

        @Override protected void onMeasure(int widthSpec, int heightSpec) {
            setMeasuredDimension((int) (68 * density), (int) (44 * density));
        }

        @Override protected void onDraw(Canvas canvas) {
            boolean animated = ArcMotion.enabled();
            float t = SystemClock.uptimeMillis() / 1000f;
            float radius = 3.6f * density;
            float spacing = 11f * density;
            float cx = getWidth() / 2f;
            float cy = getHeight() / 2f + 2f * density;
            for (int i = 0; i < 3; i++) {
                float phase = animated ? (float) Math.sin(t * 7.2f - i * .75f) : 0f;
                float lift = Math.max(0f, phase);
                dot.setAlpha((int) (255 * (.38f + .62f * lift)));
                canvas.drawCircle(cx + (i - 1) * spacing, cy - lift * 5f * density, radius * (1f + .15f * lift), dot);
            }
            if (animated && isShown()) postInvalidateOnAnimation();
        }
    }

    /** "Today 9:35 PM", or the day for older messages. */
    static String when(Context context, long time) {
        String clock = DateUtils.formatDateTime(context, time, DateUtils.FORMAT_SHOW_TIME);
        String day = DateUtils.isToday(time) ? "Today" : DateUtils.isToday(time + DateUtils.DAY_IN_MILLIS) ? "Yesterday"
                : DateUtils.formatDateTime(context, time, DateUtils.FORMAT_SHOW_DATE | DateUtils.FORMAT_ABBREV_ALL);
        return day + " " + clock;
    }

    /** The step Arc is on. The icon swaps with a spring and light sweeps across the words while it runs. */
    static final class StepPill extends LinearLayout {
        private final ImageView icon;
        private final TextView label;
        private final Matrix slide = new Matrix();
        private final int dim, bright;
        private LinearGradient sweep;
        private int shown;

        StepPill(Context context, int dim, int bright) {
            super(context);
            this.dim = dim;
            this.bright = bright;
            float density = context.getResources().getDisplayMetrics().density;
            setGravity(Gravity.CENTER_VERTICAL);
            setMinimumHeight((int) (44 * density));
            setPadding((int) (14 * density), 0, (int) (18 * density), 0);
            setWillNotDraw(false);
            icon = new ImageView(context);
            icon.setColorFilter(dim);
            LayoutParams size = new LayoutParams((int) (20 * density), (int) (20 * density));
            size.setMarginEnd((int) (9 * density));
            addView(icon, size);
            label = new TextView(context);
            label.setTextSize(15);
            label.setTextColor(dim);
            label.setSingleLine(true);
            addView(label);
        }

        void show(String step, int iconRes) {
            if (step.contentEquals(label.getText())) return;
            boolean swap = isShown();
            label.setText(step);
            float width = label.getPaint().measureText(step);
            sweep = new LinearGradient(-width / 2f, 0, width / 2f, 0, new int[]{dim, bright, dim}, null, Shader.TileMode.CLAMP);
            if (shown != iconRes) icon.setImageResource(iconRes);
            shown = iconRes;
            if (!swap) return;
            ArcMotion.popIn(icon, true);
            label.setAlpha(.2f);
            ArcMotion.alpha(label).spec(ArcMotion.GENTLE).to(1f);
        }

        @Override protected void onDraw(Canvas canvas) {
            super.onDraw(canvas);
            if (sweep == null || !ArcMotion.enabled() || !isShown()) {
                label.getPaint().setShader(null);
                return;
            }
            float width = label.getWidth();
            float at = SystemClock.uptimeMillis() % 1800 / 1800f;
            slide.setTranslate(-width * .5f + at * width * 2f, 0);
            sweep.setLocalMatrix(slide);
            label.getPaint().setShader(sweep);
            label.invalidate();
            postInvalidateOnAnimation();
        }
    }

    /** A chat bubble whose text unrolls line by line when it first appears. */
    static final class RevealText extends TextView {
        private long revealStart = -1;
        private long revealMs;

        RevealText(Context context) { super(context); }

        void reveal() {
            if (!ArcMotion.enabled()) return;
            revealStart = -2; // Start on the first drawn frame so layout is known.
            postInvalidateOnAnimation();
        }

        @Override protected void onDraw(Canvas canvas) {
            Layout layout = getLayout();
            if (revealStart == -1 || layout == null) {
                super.onDraw(canvas);
                return;
            }
            long now = SystemClock.uptimeMillis();
            int lines = layout.getLineCount();
            if (revealStart == -2) {
                revealStart = now;
                revealMs = Math.max(240, Math.min(900, lines * 75L));
            }
            float p = Math.min(1f, (now - revealStart) / (float) revealMs);
            float eased = 1f - (float) Math.pow(1f - p, 3);
            float shown = eased * lines;
            int line = Math.min(lines - 1, (int) shown);
            float frac = shown - line;
            float bottom = getTotalPaddingTop() + layout.getLineTop(line)
                    + frac * (layout.getLineBottom(line) - layout.getLineTop(line));
            if (p >= 1f) {
                revealStart = -1;
                super.onDraw(canvas);
                return;
            }
            canvas.save();
            canvas.clipRect(0, getScrollY(), getWidth(), getScrollY() + bottom);
            super.onDraw(canvas);
            canvas.restore();
            postInvalidateOnAnimation();
        }
    }

    /**
     * Wraps a message so a sideways swipe copies it. The bubble follows the finger with rubber-band
     * resistance, a copy icon grows behind it, and it springs back with the finger's velocity.
     */
    static final class SwipeToCopy extends FrameLayout {
        private final View content;
        private final ImageView icon;
        private final int direction;
        private final Runnable onCopy;
        private final int slop;
        private final float threshold;
        private float downX;
        private float downY;
        private boolean dragging;
        private boolean armed;
        private VelocityTracker velocity;

        /** {@code direction} is -1 to swipe left (your messages) or 1 to swipe right (Arc's). */
        SwipeToCopy(Context context, View content, ImageView icon, int direction, Runnable onCopy) {
            super(context);
            this.content = content;
            this.icon = icon;
            this.direction = direction;
            this.onCopy = onCopy;
            slop = ViewConfiguration.get(context).getScaledTouchSlop();
            threshold = 72 * context.getResources().getDisplayMetrics().density;
            icon.setAlpha(0f);
            icon.setScaleX(.4f);
            icon.setScaleY(.4f);
            icon.setImportantForAccessibility(IMPORTANT_FOR_ACCESSIBILITY_NO);
        }

        @Override public boolean onInterceptTouchEvent(MotionEvent event) {
            track(event);
            switch (event.getActionMasked()) {
                case MotionEvent.ACTION_DOWN:
                    downX = event.getX();
                    downY = event.getY();
                    dragging = false;
                    armed = false;
                    ArcMotion.x(content).cancel();
                    return false;
                case MotionEvent.ACTION_MOVE:
                    float dx = event.getX() - downX;
                    float dy = event.getY() - downY;
                    if (!dragging && Math.abs(dx) > slop && Math.abs(dx) > Math.abs(dy) * 1.6f
                            && Math.signum(dx) == direction) {
                        dragging = true;
                        downX += direction * slop;
                        getParent().requestDisallowInterceptTouchEvent(true);
                        cancelLongPress();
                        return true;
                    }
                    return false;
                case MotionEvent.ACTION_UP:
                case MotionEvent.ACTION_CANCEL:
                    releaseTracker();
                    return false;
                default:
                    return false;
            }
        }

        @Override public boolean onTouchEvent(MotionEvent event) {
            if (!dragging) return false;
            track(event);
            switch (event.getActionMasked()) {
                case MotionEvent.ACTION_MOVE: {
                    float raw = (event.getX() - downX) * direction;
                    float pulled = raw <= 0 ? raw * .2f : rubberBand(raw);
                    content.setTranslationX(pulled * direction);
                    float progress = Math.max(0f, Math.min(1f, pulled / threshold));
                    icon.setAlpha(progress);
                    float s = .4f + .6f * progress;
                    if (!armed) {
                        icon.setScaleX(s);
                        icon.setScaleY(s);
                    }
                    boolean nowArmed = pulled >= threshold;
                    if (nowArmed != armed) {
                        armed = nowArmed;
                        ArcMotion.tickHaptic(this);
                        ArcMotion.scale(icon).spec(ArcMotion.BOUNCY).to(armed ? 1.25f : s);
                    }
                    return true;
                }
                case MotionEvent.ACTION_UP:
                case MotionEvent.ACTION_CANCEL: {
                    float vx = 0f;
                    if (velocity != null) {
                        velocity.computeCurrentVelocity(1000);
                        vx = velocity.getXVelocity();
                    }
                    boolean copy = armed && event.getActionMasked() == MotionEvent.ACTION_UP;
                    dragging = false;
                    armed = false;
                    releaseTracker();
                    ArcMotion.x(content).spec(ArcMotion.BOUNCY).to(0f, vx, null);
                    ArcMotion.alpha(icon).spec(ArcMotion.GENTLE).to(0f);
                    ArcMotion.scale(icon).spec(ArcMotion.GENTLE).to(.4f);
                    if (copy) {
                        ArcMotion.confirmHaptic(this);
                        onCopy.run();
                    }
                    return true;
                }
                default:
                    return true;
            }
        }

        private float rubberBand(float distance) {
            if (distance <= threshold) return distance;
            float limit = threshold * .8f;
            float extra = distance - threshold;
            return threshold + limit * (1f - 1f / (extra / limit + 1f));
        }

        private void track(MotionEvent event) {
            if (velocity == null) velocity = VelocityTracker.obtain();
            velocity.addMovement(event);
        }

        private void releaseTracker() {
            if (velocity != null) {
                velocity.recycle();
                velocity = null;
            }
        }
    }
}
