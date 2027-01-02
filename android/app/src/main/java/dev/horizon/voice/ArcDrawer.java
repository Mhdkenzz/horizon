package dev.horizon.voice;

import android.annotation.SuppressLint;
import android.content.Context;
import android.graphics.Canvas;
import android.graphics.Outline;
import android.graphics.Paint;
import android.graphics.Path;
import android.graphics.Typeface;
import android.os.Build;
import android.text.TextUtils;
import android.view.Gravity;
import android.view.MotionEvent;
import android.view.View;
import android.view.ViewGroup;
import android.view.ViewConfiguration;
import android.view.ViewOutlineProvider;
import android.widget.FrameLayout;
import android.widget.ImageView;
import android.widget.LinearLayout;
import android.widget.ScrollView;
import android.widget.TextView;

import java.util.Collections;
import java.util.List;

/** The channel list. It lies behind the chat, which slides aside to show it. */
@SuppressLint("ViewConstructor")
final class ArcDrawer extends LinearLayout {
    private static final float CORNER_DP = 30;

    private final MainActivity app;
    private final FrameLayout chat;
    private final View shade;
    private final LinearLayout rows;
    private final int width;
    private List<ArcChannels.Channel> shown = Collections.emptyList();
    private String shownState = "";
    private long current, working;
    private String doing = "";
    private boolean open;
    private Object backCallback;

    /** @param chat the full-screen pane that slides aside */
    ArcDrawer(MainActivity app, FrameLayout chat) {
        super(app);
        this.app = app;
        this.chat = chat;
        setId(R.id.channel_drawer);
        setOrientation(VERTICAL);
        setVisibility(GONE);
        width = Math.min(app.getResources().getDisplayMetrics().widthPixels * 83 / 100, app.dp(360));

        LinearLayout brand = new LinearLayout(app);
        brand.setGravity(Gravity.CENTER_VERTICAL);
        brand.setPadding(app.dp(12), app.dp(16), 0, app.dp(16));
        brand.addView(new ArcAvatarView(app), new LayoutParams(app.dp(48), app.dp(48)));
        TextView name = text("Arc", 24, app.ui.onSurface);
        name.setTypeface(null, Typeface.BOLD);
        if (Build.VERSION.SDK_INT >= 28) name.setAccessibilityHeading(true);
        name.setPadding(app.dp(12), 0, 0, 0);
        brand.addView(name);
        addView(brand);
        View line = new View(app);
        line.setBackgroundColor(app.ui.outline);
        LayoutParams lineSize = new LayoutParams(-1, app.dp(1));
        lineSize.setMargins(app.dp(12), 0, app.dp(16), app.dp(12));
        addView(line, lineSize);

        ScrollView list = new ScrollView(app);
        list.setVerticalFadingEdgeEnabled(true);
        rows = new LinearLayout(app);
        rows.setOrientation(VERTICAL);
        list.addView(rows);
        LayoutParams listSize = new LayoutParams(-1, 0, 1);
        listSize.setMarginEnd(app.dp(10));
        addView(list, listSize);

        LinearLayout settings = row(R.drawable.ic_settings, app.ui.onSurfaceVariant, "Settings", "", false);
        settings.setId(R.id.setup_toggle);
        settings.setOnClickListener(v -> app.setSettingsOpen(!app.settingsOpen()));
        addView(settings);

        shade = new View(app);
        shade.setBackground(app.outlined(0x99000000, (int) CORNER_DP, app.ui.outline));
        shade.setContentDescription("Close channels");
        shade.setAlpha(0f);
        shade.setVisibility(GONE);
        shade.setOnClickListener(v -> setOpen(false));
        shade.setOnTouchListener(new Drag());
        chat.addView(shade, new FrameLayout.LayoutParams(-1, -1));
        chat.setOutlineProvider(new ViewOutlineProvider() {
            @Override public void getOutline(View view, Outline outline) {
                outline.setRoundRect(0, 0, view.getWidth(), view.getHeight(), app.dp((int) CORNER_DP));
            }
        });
    }

    int width() { return width; }

    boolean isOpen() { return open; }

    void setOpen(boolean next) {
        if (open == next) return;
        open = next;
        back(next);
        View page = chat.getChildAt(0);
        // Neither a screen reader nor a keyboard should reach the chat while it is out of the way.
        page.setImportantForAccessibility(next ? IMPORTANT_FOR_ACCESSIBILITY_NO_HIDE_DESCENDANTS : IMPORTANT_FOR_ACCESSIBILITY_AUTO);
        ((ViewGroup) page).setDescendantFocusability(next ? FOCUS_BLOCK_DESCENDANTS : FOCUS_BEFORE_DESCENDANTS);
        if (next) {
            fill();
            app.hideKeyboard();
            setVisibility(VISIBLE);
            shade.setVisibility(VISIBLE);
            chat.setClipToOutline(true);
        }
        settle();
    }

    private void settle() {
        ArcMotion.alpha(shade).spec(ArcMotion.GENTLE).to(open ? 1f : 0f);
        ArcMotion.x(chat).spec(ArcMotion.GENTLE).to(open ? width : 0f, () -> {
            if (open) return;
            setVisibility(GONE);
            shade.setVisibility(GONE);
            chat.setClipToOutline(false);
        });
    }

    /** The chat pane can be dragged back, or tapped. */
    private final class Drag implements OnTouchListener {
        private float downX;
        private boolean dragging;

        @SuppressLint("ClickableViewAccessibility")  // A tap falls through to the click listener.
        @Override public boolean onTouch(View view, MotionEvent event) {
            float moved = event.getRawX() - downX;
            switch (event.getActionMasked()) {
                case MotionEvent.ACTION_DOWN:
                    downX = event.getRawX();
                    dragging = false;
                    return false;
                case MotionEvent.ACTION_MOVE:
                    if (!open || !dragging && Math.abs(moved) < ViewConfiguration.get(app).getScaledTouchSlop()) return false;
                    dragging = true;
                    ArcMotion.x(chat).cancel();
                    chat.setTranslationX(Math.max(0f, Math.min(width, width + moved)));
                    shade.setAlpha(chat.getTranslationX() / width);
                    return true;
                case MotionEvent.ACTION_UP:
                case MotionEvent.ACTION_CANCEL:
                    if (!dragging) return false;
                    view.setPressed(false);
                    if (event.getActionMasked() == MotionEvent.ACTION_UP && moved < -width / 5f) setOpen(false);
                    else settle();
                    return true;
                default:
                    return dragging;
            }
        }
    }

    /** Android 13+ sends back gestures to registered callbacks instead of onBackPressed. */
    private void back(boolean listen) {
        if (Build.VERSION.SDK_INT < 33) return;
        android.window.OnBackInvokedDispatcher dispatcher = app.getOnBackInvokedDispatcher();
        if (listen) {
            android.window.OnBackInvokedCallback callback = () -> setOpen(false);
            backCallback = callback;
            dispatcher.registerOnBackInvokedCallback(android.window.OnBackInvokedDispatcher.PRIORITY_DEFAULT, callback);
        } else if (backCallback != null) {
            dispatcher.unregisterOnBackInvokedCallback((android.window.OnBackInvokedCallback) backCallback);
            backCallback = null;
        }
    }

    /** @param working the channel Arc is answering in, or 0; @param doing what it is doing there */
    void show(List<ArcChannels.Channel> channels, long current, long working, String doing) {
        shown = channels;
        this.current = current;
        this.working = working;
        this.doing = doing;
        // Nobody sees a closed drawer, so its rows wait until it opens.
        if (getVisibility() == VISIBLE) fill();
    }

    private void fill() {
        StringBuilder state = new StringBuilder().append(current).append('|').append(working).append('|').append(doing);
        for (ArcChannels.Channel channel : shown) {
            state.append('\n').append(channel.id).append(channel.unread).append(channel.icon).append(channel.name).append('\n').append(channel.about);
        }
        // Rebuilding a row under the user's finger would lose the tap.
        if (state.toString().equals(shownState)) return;
        shownState = state.toString();
        rows.removeAllViews();
        for (ArcChannels.Channel channel : shown) {
            boolean selected = channel.id == current;
            String about = channel.id == working ? (doing.isEmpty() ? "Thinking" : doing) : channel.about;
            LinearLayout row = row(ArcChannels.icon(channel), ArcChannels.color(channel), channel.name, about,
                    channel.unread && !selected);
            row.setSelected(selected);
            row.setBackground(selected ? app.selectedRow() : app.rippleBackground(0, 24));
            row.setOnClickListener(v -> {
                setOpen(false);
                app.openChannel(channel.id);
            });
            if (channel.id == ArcChannels.MAIN) {
                rows.addView(row);
                continue;
            }
            row.setOnLongClickListener(v -> {
                new ArcChannelEditor(app, channel).show();
                return true;
            });
            LinearLayout branch = new LinearLayout(app);
            branch.addView(new Branch(app, app.ui.outline), new LayoutParams(app.dp(44), -1));
            branch.addView(row, new LayoutParams(0, -2, 1));
            rows.addView(branch);
        }
        LinearLayout add = row(R.drawable.ic_plus, app.ui.onSurface, "New channel", "", false);
        add.setId(R.id.new_channel);
        add.setOnClickListener(v -> new ArcChannelEditor(app, null).show());
        rows.addView(add);
    }

    private LinearLayout row(int icon, int color, String name, String about, boolean unread) {
        LinearLayout row = new LinearLayout(app);
        row.setGravity(Gravity.CENTER_VERTICAL);
        row.setMinimumHeight(app.dp(60));
        row.setPadding(app.dp(12), app.dp(8), app.dp(14), app.dp(8));
        row.setBackground(app.rippleBackground(0, 24));
        ArcMotion.press(row);
        ImageView image = new ImageView(app);
        image.setImageResource(icon);
        image.setColorFilter(color);
        row.addView(image, new LayoutParams(app.dp(28), app.dp(28)));
        LinearLayout words = new LinearLayout(app);
        words.setOrientation(VERTICAL);
        words.addView(text(name, 18, app.ui.onSurface));
        if (!about.isEmpty()) words.addView(text(about, 13, app.ui.onSurfaceVariant));
        LayoutParams wordsSize = new LayoutParams(0, -2, 1);
        wordsSize.setMarginStart(app.dp(14));
        row.addView(words, wordsSize);
        if (unread) {
            LayoutParams dotSize = new LayoutParams(app.dp(9), app.dp(9));
            dotSize.setMarginStart(app.dp(10));
            row.addView(app.dot(), dotSize);
        }
        row.setContentDescription(name + (about.isEmpty() ? "" : ". " + about) + (unread ? ". New reply" : ""));
        return row;
    }

    private TextView text(String value, int size, int color) {
        TextView text = new TextView(app);
        text.setText(value);
        text.setTextSize(size);
        text.setTextColor(color);
        text.setSingleLine(true);
        text.setEllipsize(TextUtils.TruncateAt.END);
        return text;
    }

    /** The line that hangs a channel under the main one. */
    private static final class Branch extends View {
        private final Paint paint = new Paint(Paint.ANTI_ALIAS_FLAG);
        private final Path path = new Path();

        Branch(Context context, int color) {
            super(context);
            paint.setStyle(Paint.Style.STROKE);
            paint.setStrokeCap(Paint.Cap.ROUND);
            paint.setColor(color);
            paint.setStrokeWidth(getResources().getDisplayMetrics().density * 1.5f);
            setImportantForAccessibility(IMPORTANT_FOR_ACCESSIBILITY_NO);
        }

        @Override protected void onSizeChanged(int w, int h, int oldW, int oldH) {
            float dp = getResources().getDisplayMetrics().density;
            path.reset();
            path.moveTo(26 * dp, 0);
            path.lineTo(26 * dp, h / 2f - 12 * dp);
            path.quadTo(26 * dp, h / 2f, 38 * dp, h / 2f);
        }

        @Override protected void onDraw(Canvas canvas) { canvas.drawPath(path, paint); }
    }
}
