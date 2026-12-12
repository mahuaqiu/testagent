use crate::win_recorder::error::RecorderError;
use windows::core::PCWSTR;
use windows::Win32::Media::MediaFoundation::*;
use windows::Win32::System::ProcessStatus::{GetProcessMemoryInfo, PROCESS_MEMORY_COUNTERS};
use windows::Win32::System::Threading::GetCurrentProcess;

/// 输出当前 sidecar 进程的 Windows 工作集和 Private Bytes。
pub fn log_process_memory(stage: &str) {
    unsafe {
        let mut counters = PROCESS_MEMORY_COUNTERS::default();
        if GetProcessMemoryInfo(
            GetCurrentProcess(),
            &mut counters,
            std::mem::size_of::<PROCESS_MEMORY_COUNTERS>() as u32,
        )
        .is_ok()
        {
            let working_set_mb = counters.WorkingSetSize as f64 / 1024.0 / 1024.0;
            let private_mb = counters.PagefileUsage as f64 / 1024.0 / 1024.0;
            log_stderr!(
                "[recording-diag] memory stage={} working_set_mb={:.1} private_mb={:.1}",
                stage, working_set_mb, private_mb
            );
        } else {
            log_stderr!("[recording-diag] memory stage={} unavailable", stage);
        }
    }
}

/// Media Foundation SinkWriter 封装
///
/// 负责将帧数据编码为 MP4 视频
pub struct MFSinkWriter {
    sink_writer: IMFSinkWriter,
    stream_index: u32,
    frame_count: u64,
    width: u32,
    height: u32,
    fps: u32,
}

// 手动实现 Send trait
unsafe impl Send for MFSinkWriter {}

impl MFSinkWriter {
    /// 创建 SinkWriter
    ///
    /// # 参数
    /// - output_path: 输出文件路径
    /// - width: 视频宽度
    /// - height: 视频高度
    /// - fps: 帧率
    /// - audio: 是否包含音频（当前版本不支持）
    ///
    /// # 说明
    /// 输入类型为 MFVideoFormat_NV12，输出类型为 MFVideoFormat_H264
    /// 分辨率会自动对齐到 16 倍数（H264 编码器要求）
    pub fn new(
        output_path: &str,
        width: u32,
        height: u32,
        fps: u32,
        audio: bool,
    ) -> Result<Self, RecorderError> {
        if audio {
            return Err(RecorderError::InvalidParam(
                "Audio encoding is not supported in this version".into(),
            ));
        }

        // 分辨率对齐：宽高必须是 2 的倍数（YUV420 编码要求）
        let aligned_width = (width + 1) & !1u32;
        let aligned_height = (height + 1) & !1u32;

        unsafe {
            // 启动 Media Foundation
            MFStartup(MFSTARTUP_LITE, 0)
                .map_err(|e| RecorderError::MFError(format!("MFStartup 失败: {}", e)))?;

            // 设置输出文件路径
            let path_wide: Vec<u16> = output_path.encode_utf16().chain(Some(0)).collect();

            // 优先选择硬件视频变换，避免默认软件 H.264 MFT 在首帧时申请数百 MB 缓存。
            // 不设置 MF_SINK_WRITER_DISABLE_THROTTLING，避免异步样本无限制积压。
            let mut sink_attributes = None;
            MFCreateAttributes(&mut sink_attributes, 4)
                .map_err(|e| RecorderError::MFError(format!("创建 SinkWriter 属性失败: {}", e)))?;
            let sink_attributes = sink_attributes.ok_or_else(|| {
                RecorderError::MFError("创建 SinkWriter 属性返回空对象".into())
            })?;
            sink_attributes
                .SetUINT32(&MF_READWRITE_ENABLE_HARDWARE_TRANSFORMS, 1)
                .map_err(|e| RecorderError::MFError(format!("设置硬件变换属性失败: {}", e)))?;
            sink_attributes
                .SetUINT32(&MF_LOW_LATENCY, 1)
                .map_err(|e| RecorderError::MFError(format!("设置录制低延迟属性失败: {}", e)))?;
            log_stderr!(
                "[recording-diag] sink attributes hardware_transforms=true low_latency=true throttling=default"
            );

            // 使用 MFCreateSinkWriterFromURL 自动创建 MP4 Sink
            let sink_writer = MFCreateSinkWriterFromURL(
                PCWSTR(path_wide.as_ptr()),
                None,
                Some(&sink_attributes),
            )
            .map_err(|e| RecorderError::MFError(format!("创建 SinkWriter 失败: {}", e)))?;

            // 创建输出媒体类型（H264）- 完整配置
            let output_type = MFCreateMediaType().map_err(|e| {
                RecorderError::MFError(format!("创建 Output MediaType 失败: {}", e))
            })?;

            output_type
                .SetGUID(&MF_MT_MAJOR_TYPE, &MFMediaType_Video)
                .map_err(|e| RecorderError::MFError(format!("设置输出主类型失败: {}", e)))?;

            output_type
                .SetGUID(&MF_MT_SUBTYPE, &MFVideoFormat_H264)
                .map_err(|e| RecorderError::MFError(format!("设置输出子类型失败: {}", e)))?;

            // 设置交错模式（逐行扫描）
            output_type
                .SetUINT32(&MF_MT_INTERLACE_MODE, MFVideoInterlace_Progressive.0 as u32)
                .map_err(|e| RecorderError::MFError(format!("设置输出交错模式失败: {}", e)))?;

            // 设置帧大小（对齐后的分辨率）
            output_type
                .SetUINT64(
                    &MF_MT_FRAME_SIZE,
                    ((aligned_width as u64) << 32) | (aligned_height as u64),
                )
                .map_err(|e| RecorderError::MFError(format!("设置输出帧大小失败: {}", e)))?;

            // 设置帧率（分子/分母格式）
            output_type
                .SetUINT64(&MF_MT_FRAME_RATE, ((fps as u64) << 32) | 1u64)
                .map_err(|e| RecorderError::MFError(format!("设置输出帧率失败: {}", e)))?;

            // 设置像素宽高比 (PAR) = 1:1（必须设置）
            output_type
                .SetUINT64(&MF_MT_PIXEL_ASPECT_RATIO, (1u64 << 32) | 1u64)
                .map_err(|e| RecorderError::MFError(format!("设置输出像素宽高比失败: {}", e)))?;

            // 设置平均码率（根据分辨率选择）
            let bitrate = if aligned_width >= 3840 {
                8000000 // 4K: 8 Mbps
            } else if aligned_width >= 1920 {
                5000000 // 1080P: 5 Mbps
            } else {
                2000000 // 720P 及以下: 2 Mbps
            };
            output_type
                .SetUINT32(&MF_MT_AVG_BITRATE, bitrate)
                .map_err(|e| RecorderError::MFError(format!("设置输出码率失败: {}", e)))?;

            // 添加流
            let stream_index = sink_writer
                .AddStream(&output_type)
                .map_err(|e| RecorderError::MFError(format!("添加流失败: {}", e)))?;

            // 设置输入类型（NV12）- 使用对齐后的分辨率
            let input_type = MFCreateMediaType()
                .map_err(|e| RecorderError::MFError(format!("创建 Input MediaType 失败: {}", e)))?;

            input_type
                .SetGUID(&MF_MT_MAJOR_TYPE, &MFMediaType_Video)
                .map_err(|e| RecorderError::MFError(format!("设置输入主类型失败: {}", e)))?;

            input_type
                .SetGUID(&MF_MT_SUBTYPE, &MFVideoFormat_NV12)
                .map_err(|e| RecorderError::MFError(format!("设置输入子类型失败: {}", e)))?;

            // 设置交错模式
            input_type
                .SetUINT32(&MF_MT_INTERLACE_MODE, MFVideoInterlace_Progressive.0 as u32)
                .map_err(|e| RecorderError::MFError(format!("设置输入交错模式失败: {}", e)))?;

            // 设置帧大小（对齐后的分辨率）
            input_type
                .SetUINT64(
                    &MF_MT_FRAME_SIZE,
                    ((aligned_width as u64) << 32) | (aligned_height as u64),
                )
                .map_err(|e| RecorderError::MFError(format!("设置输入帧大小失败: {}", e)))?;

            // 设置帧率
            input_type
                .SetUINT64(&MF_MT_FRAME_RATE, ((fps as u64) << 32) | 1u64)
                .map_err(|e| RecorderError::MFError(format!("设置输入帧率失败: {}", e)))?;

            // 设置像素宽高比
            input_type
                .SetUINT64(&MF_MT_PIXEL_ASPECT_RATIO, (1u64 << 32) | 1u64)
                .map_err(|e| RecorderError::MFError(format!("设置输入像素��高比失败: {}", e)))?;

            // 设置所有样本独立（未压缩格式必须）
            input_type
                .SetUINT32(&MF_MT_ALL_SAMPLES_INDEPENDENT, 1)
                .map_err(|e| RecorderError::MFError(format!("设置样本独立属性失败: {}", e)))?;

            // 设置默认 stride（NV12 的 Y 平面为每像素 1 字节）
            // stride 以 32 位有符号整数形式存储在 UINT32 中
            let stride = aligned_width as i32 as u32;
            input_type
                .SetUINT32(&MF_MT_DEFAULT_STRIDE, stride)
                .map_err(|e| RecorderError::MFError(format!("设置默认 stride 失败: {}", e)))?;

            // 设置输入类型（NULL 表示使用默认编码器）
            sink_writer
                .SetInputMediaType(stream_index, &input_type, None)
                .map_err(|e| RecorderError::MFError(format!("设置输入类型失败: {}", e)))?;

            log_stderr!(
                "[recording-diag] writer initialized width={} height={} input=NV12 input_buffer_bytes={}",
                aligned_width, aligned_height, aligned_width * aligned_height * 3 / 2
            );
            log_process_memory("writer_initialized");

            Ok(Self {
                sink_writer,
                stream_index,
                frame_count: 0,
                width: aligned_width,
                height: aligned_height,
                fps,
            })
        }
    }

    /// 开始录制
    pub fn begin_writing(&mut self) -> Result<(), RecorderError> {
        unsafe {
            self.sink_writer
                .BeginWriting()
                .map_err(|e| RecorderError::MFError(format!("BeginWriting 失败: {}", e)))?;
        }
        Ok(())
    }

    /// 写入一帧
    ///
    /// 时间戳由调用方根据 capture_pts 状态机计算后传入；
    /// frame_count 仅作统计，不再参与时间计算。
    pub fn write_sample(
        &mut self,
        sample: &IMFSample,
        timestamp_100ns: i64,
        duration_100ns: i64,
    ) -> Result<(), RecorderError> {
        let duration = duration_100ns.max(1);

        unsafe {
            sample
                .SetSampleTime(timestamp_100ns)
                .map_err(|e| RecorderError::MFError(format!("设置样本时间失败: {}", e)))?;

            sample
                .SetSampleDuration(duration)
                .map_err(|e| RecorderError::MFError(format!("设置样本持续时间失败: {}", e)))?;
            self.sink_writer
                .WriteSample(self.stream_index, sample)
                .map_err(|e| RecorderError::MFError(format!("写入样本失败: {}", e)))?;

            self.frame_count += 1;
        }
        Ok(())
    }

    /// 结束录制
    pub fn finalize(&mut self) -> Result<(), RecorderError> {
        log_process_memory("before_finalize");
        unsafe {
            self.sink_writer
                .Finalize()
                .map_err(|e| RecorderError::MFError(format!("Finalize 失败: {}", e)))?;
        }
        log_process_memory("after_finalize");
        Ok(())
    }

    /// 获取视频宽度
    pub fn width(&self) -> u32 {
        self.width
    }

    /// 获取视频高度
    pub fn height(&self) -> u32 {
        self.height
    }

    /// 获取已编码帧数
    pub fn frame_count(&self) -> u64 {
        self.frame_count
    }
}

impl Drop for MFSinkWriter {
    fn drop(&mut self) {
        unsafe {
            let _ = self.sink_writer.Flush(self.stream_index);
        }
    }
}
