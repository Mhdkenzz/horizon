package dev.horizon.voice;

import android.content.Context;
import android.graphics.Canvas;
import android.graphics.Paint;
import android.graphics.RadialGradient;
import android.graphics.RectF;
import android.graphics.Shader;
import android.os.SystemClock;
import android.view.View;

/**
 * Arc's face: a warm orb with a comet arc orbiting it and two eyes that blink and look around. While Arc thinks,
 * the arc keeps changing shape (clover, ripple, tilted orbit), and each kind of step holds a shape of its own.
 * It redraws every frame only while listening, thinking, speaking or settling after a change; at rest it
 * is static apart from an occasional blink, so it costs nothing on an idle 120 Hz screen.
 */
final class ArcAvatarView extends View {
    static final int IDLE = 0;
    static final int LISTENING = 1;
    static final int THINKING = 2;
    static final int SPEAKING = 3;

    /** What the arc does while thinking: wander through every shape, or stay with one. */
    static final int FREE = 0, CLOVER = 1, RIPPLE = 2, ORBIT = 3;
    // How far each shape pushes the arc out in 3 and 7 lobes, and how far it tips over into an orbit.
    private static final float[][] SHAPES = {{0f, 0f, 0f}, {.17f, 0f, 0f}, {0f, .075f, 0f}, {0f, 0f, 1f}, {.09f, .045f, .35f}};
    private static final long SHAPE_MS = 1500;
    private static final int STEPS = 72;

    private static final long IDLE_SETTLE_MS = 6000;

    private final Paint glow = new Paint(Paint.ANTI_ALIAS_FLAG);
    private final Paint orb = new Paint(Paint.ANTI_ALIAS_FLAG);
    private final Paint shine = new Paint(Paint.ANTI_ALIAS_FLAG);
    private final Paint ring = new Paint(Paint.ANTI_ALIAS_FLAG);
    private final Paint head = new Paint(Paint.ANTI_ALIAS_FLAG);
    private final Paint eye = new Paint(Paint.ANTI_ALIAS_FLAG);
    private final RectF arcBounds = new RectF();
    private final RectF eyeBounds = new RectF();

    private int state = IDLE;
    private int shape = FREE;
    private float lobes, ripple, tilt;
    private float levelTarget;
    private float level;
    private float energy;
    private float angle = -90f;
    private float sweep = 110f;
    private float lookX;
    private float lookY;
    private long lastFrame;
    private long activeUntil;
    private long blinkStart = -1;
    private final Runnable blink = this::blink;

    ArcAvatarView(Context context) {
        super(context);
        ring.setStyle(Paint.Style.STROKE);
        ring.setStrokeCap(Paint.Cap.ROUND);
        eye.setColor(0xff2a1210);
        head.setColor(0xfffff1ea);
        setImportantForAccessibility(IMPORTANT_FOR_ACCESSIBILITY_NO);
        setLayerType(LAYER_TYPE_NONE, null);
    }

    void setState(int next) {
        if (state == next) return;
        state = next;
        if (next != LISTENING) levelTarget = 0f;
        wake();
    }

    int state() { return state; }

    void setShape(int next) { shape = next; }

    /** Microphone level from the speech recognizer's RMS dB, roughly -2 to 10. */
    void setRms(float rmsDb) {
        levelTarget = Math.max(0f, Math.min(1f, (rmsDb + 2f) / 12f));
        if (state == LISTENING) wake();
    }

    /** Runs the idle motion for a few seconds, e.g. after the user sends or the screen returns. */
    void wake() {
        activeUntil = SystemClock.uptimeMillis() + IDLE_SETTLE_MS;
        lastFrame = 0;
        postInvalidateOnAnimation();
    }

    @Override protected void onAttachedToWindow() {
        super.onAttachedToWindow();
        scheduleBlink();
        wake();
    }

    @Override protected void onDetachedFromWindow() {
        removeCallbacks(blink);
        super.onDetachedFromWindow();
    }

    private void scheduleBlink() {
        removeCallbacks(blink);
        postDelayed(blink, 2600 + (long) (Math.random() * 3800));
    }

    private void blink() {
        if (ArcMotion.enabled() && isShown()) {
            blinkStart = SystemClock.uptimeMillis();
            postInvalidateOnAnimation();
        }
        scheduleBlink();
    }

    @Override protected void onSizeChanged(int w, int h, int oldw, int oldh) {
        float cx = w / 2f, cy = h / 2f, r = Math.min(w, h) / 2f;
        glow.setShader(new RadialGradient(cx, cy, r,
                new int[]{0x66ff886f, 0x26ff886f, 0x00ff886f}, new float[]{.45f, .75f, 1f},
                Shader.TileMode.CLAMP));
        float core = r * .6f;
        orb.setShader(new RadialGradient(cx - core * .35f, cy - core * .45f, core * 1.55f,
                new int[]{0xffffc6b4, 0xfff57561, 0xffb64037, 0xff6e211c},
                new float[]{0f, .38f, .78f, 1f}, Shader.TileMode.CLAMP));
        shine.setShader(new RadialGradient(cx - core * .38f, cy - core * .48f, core * .5f,
                new int[]{0x80ffffff, 0x00ffffff}, null, Shader.TileMode.CLAMP));
        ring.setStrokeWidth(Math.max(2f, r * .075f));
        float orbit = r * .84f;
        arcBounds.set(cx - orbit, cy - orbit, cx + orbit, cy + orbit);
    }

    @Override protected void onDraw(Canvas canvas) {
        long now = SystemClock.uptimeMillis();
        boolean animated = ArcMotion.enabled();
        float dt = lastFrame == 0 ? 0f : Math.min(.05f, (now - lastFrame) / 1000f);
        lastFrame = now;
        float t = now / 1000f;
        boolean active = state != IDLE || now < activeUntil;

        if (state == SPEAKING) levelTarget = ArcVoice.level();
        // Smooth the inputs so the mic level and state changes never jump.
        float k = 1f - (float) Math.exp(-dt * 14f);
        level += (levelTarget - level) * k;
        float energyTarget = state == THINKING ? 1f : state == LISTENING || state == SPEAKING ? .6f + level * .4f : 0f;
        energy += (energyTarget - energy) * (1f - (float) Math.exp(-dt * 5f));

        float idleFade = state == IDLE ? Math.max(0f, Math.min(1f, (activeUntil - now) / 1200f)) : 1f;
        float spin = state == THINKING ? 420f : state == LISTENING ? 150f : state == SPEAKING ? 100f : 70f * idleFade;
        angle = (angle + spin * dt) % 360f;
        float sweepTarget = state == THINKING ? 160f + 90f * (float) Math.sin(t * 3.1f)
                : state == LISTENING || state == SPEAKING ? 200f + 120f * level : 110f;
        sweep += (sweepTarget - sweep) * (1f - (float) Math.exp(-dt * 6f));

        float lookTargetX = state == THINKING ? .55f * (float) Math.sin(t * 1.7f)
                : state == LISTENING ? 0f : .25f * (float) Math.sin(t * .6f) * idleFade;
        float lookTargetY = state == LISTENING ? -.35f : state == THINKING ? -.15f : 0f;
        lookX += (lookTargetX - lookX) * (1f - (float) Math.exp(-dt * 6f));
        lookY += (lookTargetY - lookY) * (1f - (float) Math.exp(-dt * 6f));

        float w = getWidth(), h = getHeight();
        float cx = w / 2f, cy = h / 2f, r = Math.min(w, h) / 2f;
        float breath = animated ? 1f + .025f * (float) Math.sin(t * 2.2f) * Math.max(idleFade, energy) : 1f;
        float pulse = 1f + level * .08f;

        // Glow breathes with energy and the voice level.
        canvas.save();
        float glowScale = .82f + .12f * energy + .14f * level;
        canvas.scale(glowScale * breath, glowScale * breath, cx, cy);
        glow.setAlpha((int) (255 * (.55f + .45f * energy)));
        canvas.drawCircle(cx, cy, r, glow);
        canvas.restore();

        float[] target = SHAPES[state != THINKING ? 0 : shape != FREE ? shape : 1 + (int) (now / SHAPE_MS % (SHAPES.length - 1))];
        float morph = 1f - (float) Math.exp(-dt * 5f);
        lobes += (target[0] - lobes) * morph;
        ripple += (target[1] - ripple) * morph;
        tilt += (target[2] - tilt) * morph;
        drawArc(canvas, cx, cy, t, false);

        canvas.save();
        canvas.scale(breath * pulse, breath * pulse, cx, cy);
        float core = r * .6f;
        canvas.drawCircle(cx, cy, core, orb);
        canvas.drawCircle(cx, cy, core, shine);

        // Eyes: capsules that blink, widen while listening and dart while thinking.
        float blinkAmount = 1f;
        if (blinkStart >= 0) {
            float p = (now - blinkStart) / 170f;
            if (p >= 1f) blinkStart = -1;
            else blinkAmount = Math.max(.08f, Math.abs(1f - 2f * p));
        }
        float eyeW = core * .17f;
        float eyeH = core * (state == LISTENING ? .4f : .33f) * blinkAmount;
        float gap = core * .26f;
        float ex = cx + lookX * core * .22f;
        float ey = cy - core * .05f + lookY * core * .2f;
        for (int side = -1; side <= 1; side += 2) {
            float x = ex + side * gap;
            eyeBounds.set(x - eyeW / 2f, ey - eyeH / 2f, x + eyeW / 2f, ey + eyeH / 2f);
            canvas.drawRoundRect(eyeBounds, eyeW / 2f, eyeW / 2f, eye);
        }
        canvas.restore();
        drawArc(canvas, cx, cy, t, true);

        boolean blinking = blinkStart >= 0;
        if (animated && (active || blinking || Math.abs(level - levelTarget) > .01f)) {
            postInvalidateOnAnimation();
        } else {
            lastFrame = 0;
        }
    }

    /**
     * Draws the half of the arc behind the orb, or the half in front of it. It is a circle whose radius swells into
     * lobes and whose plane tips toward the viewer; a flat one is all behind. The tail thins and darkens, in opaque
     * colors so that neighbouring pieces don't show where they overlap.
     */
    private void drawArc(Canvas canvas, float cx, float cy, float t, boolean front) {
        if (front && tilt < .02f) return;
        float orbit = arcBounds.width() / 2f;
        float squash = 1f - .68f * tilt;
        float lean = -.42f * tilt;
        float cos = (float) Math.cos(lean), sin = (float) Math.sin(lean);
        float width = ring.getStrokeWidth();
        float bright = .6f + .4f * energy;
        float lastX = 0f, lastY = 0f;
        for (int i = 0; i <= STEPS; i++) {
            float along = i / (float) STEPS;
            double a = Math.toRadians(angle - sweep * (1f - along));
            float reach = orbit * (1f - lobes - ripple
                    + lobes * (float) Math.sin(3 * a + t * 1.3f) + ripple * (float) Math.sin(7 * a - t * 2.1f));
            float px = reach * (float) Math.cos(a), py = reach * (float) Math.sin(a) * squash;
            float x = cx + px * cos - py * sin, y = cy + px * sin + py * cos;
            boolean near = tilt >= .02f && Math.sin(a) > 0;
            if (i > 0 && near == front) {
                ring.setStrokeWidth(width * (.18f + .82f * along));
                ring.setColor(mix(0xff3a1a15, 0xffffd9cc, along * bright));
                canvas.drawLine(lastX, lastY, x, y, ring);
                if (i == STEPS) canvas.drawCircle(x, y, width * (.75f + .35f * energy), head);
            }
            lastX = x;
            lastY = y;
        }
        ring.setStrokeWidth(width);
    }

    private static int mix(int from, int to, float amount) {
        int color = 0xff000000;
        for (int shift = 0; shift <= 16; shift += 8) {
            int a = from >> shift & 0xff, b = to >> shift & 0xff;
            color |= (int) (a + (b - a) * amount) << shift;
        }
        return color;
    }

    @Override protected void onWindowVisibilityChanged(int visibility) {
        super.onWindowVisibilityChanged(visibility);
        if (visibility == VISIBLE) wake();
    }

    @Override protected void onVisibilityChanged(View changedView, int visibility) {
        super.onVisibilityChanged(changedView, visibility);
        if (visibility == VISIBLE) wake();
    }
}
