use crate::win_recorder::bgra_to_nv12::bgra_to_nv12_into;
use crate::win_recorder::error::RecorderError;
use std::ptr;
use std::slice;
use windows::Win32::Graphics::Direct3D::*;
use windows::Win32::Graphics::Direct3D11::*;
use windows::Win32::Graphics::Dxgi::Common::*;
use windows::Win32::Graphics::Dxgi::*;
use windows::Win32::Media::MediaFoundation::*;

/// D3D11 纹理管理器
///
/// 实现双纹理架构：
/// - Staging 纹理：CPU 可写，用于上传帧数据
/// - GPU 纹理：DEFAULT + SHARED，用于 MF SinkWriter 编码
pub struct D3D11TextureManager {
    device: ID3D11Device,
    context: ID3D11DeviceContext,
    staging_texture: ID3D11Texture2D,
    gpu_texture: ID3D11Texture2D,
    width: u32,
    height: u32,
}

impl D3D11TextureManager {
    /// 创建 D3D11 纹理管理器
    ///
    /// # 参数
    /// - width: 纹理宽度
    /// - height: 纹理高度
    ///
    /// # 返回
    /// 成功返回 D3D11TextureManager 实例
    pub fn new(width: u32, height: u32) -> Result<Self, RecorderError> {
        unsafe {
            // 创建 D3D11 设备
            let mut device = None;
            let mut context = None;
            let mut feature_level = D3D_FEATURE_LEVEL_9_1;

            let feature_levels = [
                D3D_FEATURE_LEVEL_11_0,
                D3D_FEATURE_LEVEL_10_1,
                D3D_FEATURE_LEVEL_10_0,
                D3D_FEATURE_LEVEL_9_3,
                D3D_FEATURE_LEVEL_9_2,
                D3D_FEATURE_LEVEL_9_1,
            ];

            D3D11CreateDevice(
                None, // 默认适配器
                D3D_DRIVER_TYPE_HARDWARE,
                None,                              // 软件模块
                D3D11_CREATE_DEVICE_VIDEO_SUPPORT, // 支持视频
                Some(&feature_levels),
                D3D11_SDK_VERSION,
                Some(&mut device),
                Some(&mut feature_level),
                Some(&mut context),
            )
            .map_err(|e| RecorderError::D3D11Error(format!("创建 D3D11 设备失败: {}", e)))?;

            let device = device.ok_or_else(|| {
                RecorderError::D3D11Error("创建 D3D11 设备返回空指针".to_string())
            })?;
            let context = context.ok_or_else(|| {
                RecorderError::D3D11Error("创建 D3D11 上下文返回空指针".to_string())
            })?;

            // 创建 Staging 纹理（CPU 可读写）
            let staging_desc = D3D11_TEXTURE2D_DESC {
                Width: width,
                Height: height,
                MipLevels: 1,
                ArraySize: 1,
                Format: DXGI_FORMAT_B8G8R8A8_UNORM,
                SampleDesc: DXGI_SAMPLE_DESC {
                    Count: 1,
                    Quality: 0,
                },
                Usage: D3D11_USAGE_STAGING,
                BindFlags: 0, // Staging 纹理不需要绑定到渲染管线
                // 设置读写权限，以便后续从纹理读取数据
                CPUAccessFlags: (D3D11_CPU_ACCESS_WRITE.0 | D3D11_CPU_ACCESS_READ.0) as u32,
                MiscFlags: 0,
            };

            let mut staging_texture: Option<ID3D11Texture2D> = None;
            device
                .CreateTexture2D(&staging_desc, None, Some(&mut staging_texture as *mut _))
                .map_err(|e| {
                    RecorderError::D3D11TextureError(format!("创建 Staging 纹理失败: {}", e))
                })?;

            let staging_texture = staging_texture.ok_or_else(|| {
                RecorderError::D3D11TextureError("创建 Staging 纹理返回空指针".to_string())
            })?;

            // 创建 GPU 纹理（DEFAULT + SHARED）
            let gpu_desc = D3D11_TEXTURE2D_DESC {
                Width: width,
                Height: height,
                MipLevels: 1,
                ArraySize: 1,
                Format: DXGI_FORMAT_B8G8R8A8_UNORM,
                SampleDesc: DXGI_SAMPLE_DESC {
                    Count: 1,
                    Quality: 0,
                },
                Usage: D3D11_USAGE_DEFAULT,
                // 使用 SHADER_RESOURCE 作为通用绑定标志，兼容性更好
                // 如果需要视频编码，可以尝试 VIDEO_ENCODER，但可能需要特定硬件支持
                BindFlags: D3D11_BIND_SHADER_RESOURCE.0 as u32,
                CPUAccessFlags: 0,
                MiscFlags: D3D11_RESOURCE_MISC_SHARED.0 as u32,
            };

            let mut gpu_texture: Option<ID3D11Texture2D> = None;
            device
                .CreateTexture2D(&gpu_desc, None, Some(&mut gpu_texture as *mut _))
                .map_err(|e| {
                    RecorderError::D3D11TextureError(format!("创建 GPU 纹理失败: {}", e))
                })?;

            let gpu_texture = gpu_texture.ok_or_else(|| {
                RecorderError::D3D11TextureError("创建 GPU 纹理返回空指针".to_string())
            })?;

            Ok(Self {
                device,
                context,
                staging_texture,
                gpu_texture,
                width,
                height,
            })
        }
    }

    /// 仅上传 BGRA 帧数据到 Staging 纹理（不拷贝到 GPU）
    ///
    /// # 参数
    /// - frame_data: BGRA 格式的帧数据（每像素 4 字节）
    ///
    /// # 说明
    /// 如果输入帧尺寸小于目标尺寸，会自动填充黑边
    /// 仅上传数据到 staging 纹理（不拷贝到 GPU）
    /// 注意：使用 D3D11_MAP_READ_WRITE 以便后续水印绘制可以单独 Map 此纹理
    pub fn upload_bgra_to_staging(&self, frame_data: &[u8]) -> Result<(), RecorderError> {
        unsafe {
            let expected_width = self.width as usize;
            let expected_height = self.height as usize;
            let expected_size = expected_width * expected_height * 4;
            let actual_size = frame_data.len();

            let needs_padding = actual_size != expected_size;
            let (actual_width, actual_height) = if needs_padding {
                let guess_width = expected_width;
                let guess_height = actual_size / (guess_width * 4);
                (guess_width, guess_height)
            } else {
                (expected_width, expected_height)
            };

            // 映射 Staging 纹理
            let mut mapped_resource = D3D11_MAPPED_SUBRESOURCE::default();
            self.context
                .Map(
                    &self.staging_texture,
                    0,
                    D3D11_MAP_READ_WRITE,
                    0,
                    Some(&mut mapped_resource),
                )
                .map_err(|e| RecorderError::D3D11TextureError(format!("Map failed: {}", e)))?;

            let dst_pitch = mapped_resource.RowPitch as usize;

            // 填充逻辑
            let total_size = dst_pitch * expected_height;
            ptr::write_bytes(mapped_resource.pData, 0, total_size);

            let src_pitch = actual_width * 4;
            for row in 0..actual_height {
                let src_offset = row * src_pitch;
                let dst_offset = row * dst_pitch;
                ptr::copy_nonoverlapping(
                    frame_data.as_ptr().add(src_offset),
                    mapped_resource.pData.add(dst_offset) as *mut u8,
                    src_pitch,
                );
            }

            self.context.Unmap(&self.staging_texture, 0);
            Ok(())
        }
    }

    /// 将 Staging 纹理拷贝到 GPU 纹理
    pub fn copy_staging_to_gpu(&self) {
        unsafe {
            self.context
                .CopyResource(&self.gpu_texture, &self.staging_texture);
        }
    }

    /// 从 Staging 纹理创建 Media Foundation Sample
    ///
    /// # 说明
    /// 直接从 staging 纹理读取数据创建 MF Sample，跳过 GPU 纹理
    /// 这是最高效的路径，避免了 staging→GPU→staging 的冗余拷贝
    pub fn create_sample_from_staging(&self) -> Result<IMFSample, RecorderError> {
        unsafe {
            let sample = MFCreateSample()
                .map_err(|e| RecorderError::MFError(format!("创建 IMFSample 失败: {}", e)))?;
            let buffer_size = (self.width * self.height * 3 / 2) as u32;
            let buffer = MFCreateMemoryBuffer(buffer_size)
                .map_err(|e| RecorderError::MFError(format!("创建 Memory Buffer 失败: {}", e)))?;

            let mut mapped_resource = D3D11_MAPPED_SUBRESOURCE::default();
            self.context
                .Map(
                    &self.staging_texture,
                    0,
                    D3D11_MAP_READ,
                    0,
                    Some(&mut mapped_resource),
                )
                .map_err(|e| RecorderError::MFError(format!("映射 Staging 纹理失败: {}", e)))?;

            let src_pitch = mapped_resource.RowPitch as usize;
            let source_size = src_pitch * self.height as usize;
            let source = slice::from_raw_parts(mapped_resource.pData as *const u8, source_size);

            let mut data_ptr: *mut u8 = ptr::null_mut();
            let mut max_length = 0u32;
            let mut current_length = 0u32;
            if let Err(error) = buffer.Lock(
                &mut data_ptr,
                Some(&mut max_length),
                Some(&mut current_length),
            ) {
                self.context.Unmap(&self.staging_texture, 0);
                return Err(RecorderError::MFError(format!("锁定缓冲区失败: {}", error)));
            }

            let destination = slice::from_raw_parts_mut(data_ptr, buffer_size as usize);
            bgra_to_nv12_into(
                source,
                self.width,
                self.height,
                src_pitch,
                destination,
            );
            self.context.Unmap(&self.staging_texture, 0);

            let length_result = buffer.SetCurrentLength(buffer_size);
            let unlock_result = buffer.Unlock();
            length_result
                .map_err(|e| RecorderError::MFError(format!("设置缓冲区长度失败: {}", e)))?;
            unlock_result
                .map_err(|e| RecorderError::MFError(format!("解锁缓冲区失败: {}", e)))?;

            sample
                .AddBuffer(&buffer)
                .map_err(|e| RecorderError::MFError(format!("添加 Buffer 到 Sample 失败: {}", e)))?;
            Ok(sample)
        }
    }

    /// 创建 Media Foundation Sample（旧方法，保留兼容）
    ///
    /// # 说明
    /// 此方法先拷贝到 GPU 纹理再回读，是冗余的
    /// 建议使用 create_sample_from_staging() 代替
    #[deprecated(note = "使用 create_sample_from_staging() 代替")]
    pub fn create_mf_sample(&self) -> Result<IMFSample, RecorderError> {
        // 先确保数据在 GPU 纹理中
        self.copy_staging_to_gpu();
        // 然后回读到 staging 并创建 sample（冗余）
        // 为了兼容，委托给新方法（数据已在 staging 中）
        self.create_sample_from_staging()
    }

    /// 检测显示器尺寸
    ///
    /// # 参数
    /// - `monitor`: 显示器选择（1=主屏幕 left=0，2=副屏幕）
    ///
    /// # 返回
    /// 返回显示器尺寸 (width, height)
    ///
    /// # 错误
    /// - `MonitorNotFound`: 指定显示器不存在
    /// - `InvalidParam`: monitor 参数无效（必须为 1 或 2）
    pub fn detect_monitor(monitor: u32) -> Result<(u32, u32), RecorderError> {
        if monitor != 1 && monitor != 2 {
            return Err(RecorderError::InvalidParam("monitor must be 1 or 2".into()));
        }

        unsafe {
            // 创建 DXGI 工厂
            let factory: IDXGIFactory1 = CreateDXGIFactory1()
                .map_err(|e| RecorderError::D3D11Error(format!("创建 DXGI 工厂失败: {}", e)))?;

            // 收集所有显示器
            let mut outputs: Vec<IDXGIOutput> = Vec::new();
            let mut adapter_index = 0u32;
            loop {
                let adapter = match factory.EnumAdapters1(adapter_index) {
                    Ok(a) => a,
                    Err(_) => break,
                };

                let mut output_index = 0u32;
                loop {
                    let output = match adapter.EnumOutputs(output_index) {
                        Ok(o) => o,
                        Err(_) => break,
                    };
                    outputs.push(output);
                    output_index += 1;
                }
                adapter_index += 1;
            }

            // 按 left 坐标排序
            let mut desc_list: Vec<DXGI_OUTPUT_DESC> = outputs
                .iter()
                .map(|o| o.GetDesc())
                .collect::<Result<Vec<_>, _>>()
                .map_err(|e| RecorderError::D3D11Error(format!("获取显示器描述失败: {}", e)))?;
            desc_list.sort_by_key(|d| d.DesktopCoordinates.left);

            // 定位日志：打印枚举到的所有显示器，便于确认远程桌面/多屏场景下的分辨率来源
            for (idx, d) in desc_list.iter().enumerate() {
                let name = String::from_utf16_lossy(&d.DeviceName)
                    .trim_end_matches('\0')
                    .to_string();
                let rect = d.DesktopCoordinates;
                log_stderr!(
                    "[H264Encoder] DXGI output[{}]: name={}, rect=({},{})-({},{}) => {}x{}, attached={}",
                    idx,
                    name,
                    rect.left,
                    rect.top,
                    rect.right,
                    rect.bottom,
                    rect.right - rect.left,
                    rect.bottom - rect.top,
                    d.AttachedToDesktop.as_bool()
                );
            }

            match monitor {
                1 => {
                    // 主屏幕：left=0 的显示器
                    let primary = desc_list
                        .iter()
                        .find(|d| d.DesktopCoordinates.left == 0)
                        .ok_or(RecorderError::MonitorNotFound { monitor })?;
                    let rect = primary.DesktopCoordinates;
                    Ok((
                        (rect.right - rect.left) as u32,
                        (rect.bottom - rect.top) as u32,
                    ))
                }
                2 => {
                    // 副屏幕：另一个显示器
                    let secondary = desc_list
                        .iter()
                        .find(|d| d.DesktopCoordinates.left != 0)
                        .ok_or(RecorderError::MonitorNotFound { monitor })?;
                    let rect = secondary.DesktopCoordinates;
                    Ok((
                        (rect.right - rect.left) as u32,
                        (rect.bottom - rect.top) as u32,
                    ))
                }
                _ => Err(RecorderError::InvalidParam("monitor must be 1 or 2".into())),
            }
        }
    }

    /// 获取纹理宽度
    #[allow(dead_code)]
    pub fn width(&self) -> u32 {
        self.width
    }

    /// 获取纹理高度
    #[allow(dead_code)]
    pub fn height(&self) -> u32 {
        self.height
    }

    /// 获取 D3D11 设备上下文（用于水印绘制）
    pub fn context(&self) -> &ID3D11DeviceContext {
        &self.context
    }

    /// 获取 Staging 纹理（用于水印绘制）
    pub fn staging_texture(&self) -> &ID3D11Texture2D {
        &self.staging_texture
    }

    /// 获取 D3D11 设备
    pub fn device(&self) -> &ID3D11Device {
        &self.device
    }

    /// 获取 GPU 纹理
    #[allow(dead_code)]
    pub fn gpu_texture(&self) -> &ID3D11Texture2D {
        &self.gpu_texture
    }
}
