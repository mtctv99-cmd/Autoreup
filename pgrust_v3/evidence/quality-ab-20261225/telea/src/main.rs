fn main() -> Result<(),Box<dyn std::error::Error>> {
let args: Vec<String> = std::env::args().collect();
            let img = image::open(&args[2])?.to_rgb8();
            let (w, h) = img.dimensions();
            let mask = image::open(&args[3])?.to_luma8();
            let mut arr = ndarray::Array3::<f32>::zeros((h as usize, w as usize, 3));
            let mut msk = ndarray::Array2::<f32>::zeros((h as usize, w as usize));
            for y in 0..h as usize {
                for x in 0..w as usize {
                    let p = img.get_pixel(x as u32, y as u32);
                    arr[[y, x, 0]] = p[0] as f32;
                    arr[[y, x, 1]] = p[1] as f32;
                    arr[[y, x, 2]] = p[2] as f32;
                    msk[[y, x]] = if mask.get_pixel(x as u32, y as u32)[0] > 0 { 1.0 } else { 0.0 };
                }
            }
            inpaint::telea_inpaint(&mut arr.view_mut(), &msk.view(), 4)
                .map_err(|e| format!("{e:?}"))?;
            let mut out = image::RgbImage::new(w, h);
            for y in 0..h as usize {
                for x in 0..w as usize {
                    out.put_pixel(
                        x as u32,
                        y as u32,
                        image::Rgb([
                            arr[[y, x, 0]].round().clamp(0.0, 255.0) as u8,
                            arr[[y, x, 1]].round().clamp(0.0, 255.0) as u8,
                            arr[[y, x, 2]].round().clamp(0.0, 255.0) as u8,
                        ]),
                    );
                }
            }
            out.save(&args[4])?;
Ok(())
}
