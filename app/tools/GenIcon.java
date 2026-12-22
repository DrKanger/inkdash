import javax.imageio.ImageIO;
import java.awt.BasicStroke;
import java.awt.Color;
import java.awt.Graphics2D;
import java.awt.RenderingHints;
import java.awt.geom.Path2D;
import java.awt.geom.RoundRectangle2D;
import java.io.File;

/** 生成 InkDash 启动图标：黑色圆角方底 + 白色星芒 + 底部三个进度墨点。
 *  用法: java GenIcon.java <输出目录(res)> */
public class GenIcon {

    public static void main(String[] args) throws Exception {
        String res = args.length > 0 ? args[0] : "res";
        int[][] sizes = {{48, 1}, {72, 2}, {96, 3}, {144, 4}, {192, 5}};
        String[] dirs = {"mipmap-mdpi", "mipmap-hdpi", "mipmap-xhdpi", "mipmap-xxhdpi", "mipmap-xxxhdpi"};
        for (int i = 0; i < sizes.length; i++) {
            File out = new File(res + "/" + dirs[i]);
            out.mkdirs();
            ImageIO.write(render(sizes[i][0]), "png", new File(out, "ic_launcher.png"));
        }
        System.out.println("icons written to " + res + "/mipmap-*");
    }

    static java.awt.image.BufferedImage render(int s) {
        java.awt.image.BufferedImage img =
                new java.awt.image.BufferedImage(s, s, java.awt.image.BufferedImage.TYPE_INT_ARGB);
        Graphics2D g = img.createGraphics();
        g.setRenderingHint(RenderingHints.KEY_ANTIALIASING, RenderingHints.VALUE_ANTIALIAS_ON);
        float u = s / 48f; // 以 48dp 为基准缩放

        // 圆角方形底：黑底白边
        g.setColor(Color.BLACK);
        g.fill(new RoundRectangle2D.Float(1 * u, 1 * u, 46 * u, 46 * u, 10 * u, 10 * u));
        g.setColor(Color.WHITE);
        g.setStroke(new BasicStroke(2 * u));
        g.draw(new RoundRectangle2D.Float(2 * u, 2 * u, 44 * u, 44 * u, 9 * u, 9 * u));

        // 星芒：12 条长短交替的锥形射线
        float cx = 24 * u, cy = 21 * u;
        g.setColor(Color.WHITE);
        Path2D star = new Path2D.Float();
        int rays = 12;
        for (int i = 0; i < rays; i++) {
            double a = Math.PI * 2 * i / rays - Math.PI / 2;
            double len = (i % 2 == 0 ? 12.5 : 8.5) * u;
            double w = Math.toRadians(7);
            star.moveTo(cx, cy);
            star.lineTo(cx + Math.cos(a - w) * len * 0.35, cy + Math.sin(a - w) * len * 0.35);
            star.lineTo(cx + Math.cos(a) * len, cy + Math.sin(a) * len);
            star.lineTo(cx + Math.cos(a + w) * len * 0.35, cy + Math.sin(a + w) * len * 0.35);
            star.closePath();
        }
        g.fill(star);
        g.fillOval((int) (cx - 2.6f * u), (int) (cy - 2.6f * u), (int) (5.2f * u), (int) (5.2f * u));

        // 底部三个进度墨点：前两个实心，第三个空心（进行中）
        float dy = 38.5f * u, r = 2.1f * u, gap = 7.5f * u;
        for (int i = 0; i < 3; i++) {
            float x = cx - gap + i * gap;
            if (i < 2) {
                g.fillOval(Math.round(x - r), Math.round(dy - r), Math.round(2 * r), Math.round(2 * r));
            } else {
                g.setStroke(new BasicStroke(1.6f * u));
                g.drawOval(Math.round(x - r), Math.round(dy - r), Math.round(2 * r), Math.round(2 * r));
            }
        }
        g.dispose();
        return img;
    }
}
