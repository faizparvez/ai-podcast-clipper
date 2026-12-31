import glob
import json
import pathlib
import pickle
import shutil
import subprocess
import time
import traceback
import urllib.request
import uuid
import boto3
import cv2
from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

# import ffmpegcv
import modal
import numpy as np
from pydantic import BaseModel
import os
from google import genai
from google.genai import types as genai_types

import pysubs2
from tqdm import tqdm
import whisperx


# Used only if neither the request nor the Modal secret names a bucket
DEFAULT_S3_BUCKET = "ai-podcast-clipper-faiz"


class ProcessVideoRequest(BaseModel):
    s3_key: str
    # Sent by the frontend (env S3_BUCKET_NAME), so both sides always use the same bucket
    bucket: str | None = None
    # When both are set, the job runs in the background and reports back to callback_url
    uploaded_file_id: str | None = None
    callback_url: str | None = None


def parse_clip_moments(raw: str) -> list:
    """Turn Gemini's reply into a list of {start, end}. Raises ValueError on bad JSON."""
    cleaned = (raw or "").strip()
    if cleaned.startswith("```json"):
        cleaned = cleaned[len("```json") :].strip()
    if cleaned.startswith("```"):
        cleaned = cleaned[len("```") :].strip()
    if cleaned.endswith("```"):
        cleaned = cleaned[: -len("```")].strip()

    try:
        data = json.loads(cleaned)
    except json.JSONDecodeError as e:
        raise ValueError(f"Gemini did not return valid JSON: {cleaned[:200]!r}") from e

    if not isinstance(data, list):
        raise ValueError(f"Gemini returned {type(data).__name__}, expected a list")

    moments = []
    for item in data:
        if not isinstance(item, dict):
            continue
        try:
            start, end = float(item["start"]), float(item["end"])
        except (KeyError, TypeError, ValueError):
            continue
        if end > start:
            moments.append({"start": start, "end": end})
    return moments


image = (
    modal.Image.from_registry("nvidia/cuda:12.4.0-devel-ubuntu22.04", add_python="3.12")
    .apt_install(["ffmpeg", "libgl1-mesa-glx", "wget", "libcudnn8", "libcudnn8-dev"])
    .pip_install_from_requirements("requirements.txt")
    .run_commands(
        [
            "mkdir -p /usr/share/fonts/truetype/custom",
            "wget -O /usr/share/fonts/truetype/custom/Anton-Regular.ttf https://github.com/google/fonts/raw/main/ofl/anton/Anton-Regular.ttf",
            "fc-cache -f -v",
        ]
    )
    .add_local_dir("asd", "/asd", copy=True)
)

app = modal.App("ai-podcast-clipper", image=image)

volume = modal.Volume.from_name(
    "ai-podcast-clipper-model-cache", create_if_missing=True
)

mount_path = "/root/.cache/torch"

auth_scheme = HTTPBearer()


def create_vertical_video(
    tracks, scores, pyframes_path, pyavi_path, audio_path, output_path, framerate=25
):

    target_width = 1080
    target_height = 1920

    flist = glob.glob(os.path.join(pyframes_path, "*.jpg"))
    flist.sort()

    faces = [[] for _ in range(len(flist))]

    for tidx, track in enumerate(tracks):
        score_array = scores[tidx]
        for fidx, frame in enumerate(track["track"]["frame"].tolist()):
            slice_start = max(fidx - 30, 0)
            slice_end = min(fidx + 30, len(score_array))
            score_slice = score_array[slice_start:slice_end]
            avg_score = float(np.mean(score_slice) if len(score_slice) > 0 else 0)

            faces[frame].append(
                {
                    "track": tidx,
                    "score": avg_score,
                    "s": track["proc_track"]["s"][fidx],
                    "x": track["proc_track"]["x"][fidx],
                    "y": track["proc_track"]["y"][fidx],
                }
            )

    # Pipe raw frames straight into the container's ffmpeg and add the audio in the same pass.
    # (ffmpegcv needs NVENC, which this GPU container lacks; its CPU writer and OpenCV's writer
    # both failed here, one with a broken file, the other with a segfault.)
    ffmpeg_log_path = os.path.join(pyavi_path, "ffmpeg_vertical.log")
    ffmpeg_log = open(ffmpeg_log_path, "w")
    encoder = subprocess.Popen(
        [
            "ffmpeg", "-y",
            "-f", "rawvideo", "-pix_fmt", "bgr24",
            "-s", f"{target_width}x{target_height}", "-r", str(framerate),
            "-i", "-",
            "-i", audio_path,
            "-map", "0:v", "-map", "1:a",
            "-c:v", "libx264", "-preset", "fast", "-crf", "23", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "128k",
            "-shortest",
            output_path,
        ],
        stdin=subprocess.PIPE,
        stderr=ffmpeg_log,
    )

    def write_frame(frame):
        # Every frame must be exactly 1080x1920 (resize rounding can give 1919 rows)
        if frame.shape[0] != target_height or frame.shape[1] != target_width:
            frame = cv2.resize(frame, (target_width, target_height))
        encoder.stdin.write(np.ascontiguousarray(frame, dtype=np.uint8).tobytes())

    for fidx, fname in tqdm(
        enumerate(flist), total=len(flist), desc="Creating vertical video"
    ):
        img = cv2.imread(fname)
        if img is None:
            continue

        current_faces = faces[fidx]

        max_score_face = (
            max(current_faces, key=lambda face: face["score"])
            if current_faces
            else None
        )

        if max_score_face and max_score_face["score"] < 0:
            max_score_face = None

        if max_score_face:
            mode = "crop"
        else:
            mode = "resize"

        if mode == "resize":
            scale = target_width / img.shape[1]
            resized_height = int(img.shape[0] * scale)
            resized_image = cv2.resize(
                img, (target_width, resized_height), interpolation=cv2.INTER_AREA
            )

            scale_for_bg = max(
                target_width / img.shape[1], target_height / img.shape[0]
            )
            bg_width = int(img.shape[1] * scale_for_bg)
            bg_heigth = int(img.shape[0] * scale_for_bg)

            blurred_background = cv2.resize(img, (bg_width, bg_heigth))
            blurred_background = cv2.GaussianBlur(blurred_background, (121, 121), 0)

            crop_x = (bg_width - target_width) // 2
            crop_y = (bg_heigth - target_height) // 2
            blurred_background = blurred_background[
                crop_y : crop_y + target_height, crop_x : crop_x + target_width
            ]

            center_y = (target_height - resized_height) // 2
            blurred_background[center_y : center_y + resized_height, :] = resized_image

            write_frame(blurred_background)

        elif mode == "crop":
            scale = target_height / img.shape[0]
            resized_image = cv2.resize(
                img, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA
            )
            frame_width = resized_image.shape[1]

            center_x = int(
                max_score_face["x"] * scale if max_score_face else frame_width // 2
            )
            top_x = max(
                min(center_x - target_width // 2, frame_width - target_width), 0
            )

            image_cropped = resized_image[0:target_height, top_x : top_x + target_width]

            write_frame(image_cropped)

    encoder.stdin.close()
    return_code = encoder.wait()
    ffmpeg_log.close()
    if return_code != 0 or not os.path.exists(output_path):
        with open(ffmpeg_log_path) as f:
            print(f.read()[-3000:])
        raise RuntimeError(f"ffmpeg failed to build the vertical video (exit code {return_code})")

def create_subtitles_with_ffmpeg(
    transcript_segments: list,
    clip_start: float,
    clip_end: float,
    clip_video_path: str,
    output_path: str,
    max_words: int = 5,
):
    temp_dir = os.path.dirname(output_path)
    subtitle_path = os.path.join(temp_dir, "temp_subtitles.ass")

    clip_segments = [
        segment
        for segment in transcript_segments
        if segment.get("start") is not None
        and segment.get("end") is not None
        and segment.get("end") > clip_start
        and segment.get("start") < clip_end
    ]

    subtitles = []
    current_words = []
    current_start = None
    current_end = None

    for segment in clip_segments:
        word = segment.get("word", "").strip()
        seg_start = segment.get("start")
        seg_end = segment.get("end")

        if not word or seg_start is None or seg_end is None:
            continue

        start_rel = max(0.0, seg_start - clip_start)
        end_rel = max(0.0, seg_end - clip_start)

        if end_rel <= 0:
            continue

        if not current_words:
            current_start = start_rel
            current_end = end_rel
            current_words = [word]
        elif len(current_words) >= max_words:
            subtitles.append((current_start, current_end, " ".join(current_words)))
            current_words = [word]
            current_start = start_rel
            current_end = end_rel
        else:
            current_words.append(word)
            current_end = end_rel

    if current_words:
        subtitles.append((current_start, current_end, " ".join(current_words)))

    subs = pysubs2.SSAFile()

    subs.info["WrapStyle"] = 0
    subs.info["ScaledBorderAndShadow"] = "yes"
    subs.info["PlayResX"] = 1080
    subs.info["PlayResY"] = 1920
    subs.info["ScriptType"] = "v4.00+"

    style_name = "Default"
    new_style = pysubs2.SSAStyle()
    new_style.fontname = "Anton"
    new_style.fontsize = 140
    new_style.primarycolor = pysubs2.Color(255, 255, 255)
    new_style.outline = 2.0
    new_style.shadow = 2.0
    new_style.shadowcolor = pysubs2.Color(0, 0, 0, 128)
    new_style.alignment = 2
    new_style.marginl = 50
    new_style.marginr = 50
    new_style.marginv = 50
    new_style.spacing = 0.0

    subs.styles[style_name] = new_style

    for i, (start, end, text) in enumerate(subtitles):
        start_time = pysubs2.make_time(s=start)
        end_time = pysubs2.make_time(s=end)
        line = pysubs2.SSAEvent(
            start=start_time, end=end_time, text=text, style=style_name
        )
        subs.events.append(line)

    subs.save(subtitle_path)

    ffmpeg_cmd = (
        f'ffmpeg -y -i {clip_video_path} -vf "ass={subtitle_path}" '
        f"-c:v h264 -preset fast -crf 23 {output_path}"
    )

    subprocess.run(ffmpeg_cmd, shell=True, check=True)


def process_clip(
    base_dir: str,
    original_video_path: str,
    s3_key: str,
    start_time: float,
    end_time: float,
    clip_index: int,
    transcript_segments: list,
    bucket: str,
):
    clip_name = f"clip_{clip_index}"
    s3_key_dir = os.path.dirname(s3_key)
    output_s3_key = f"{s3_key_dir}/{clip_name}.mp4"
    print(f"Output S3 key: {output_s3_key}")

    clip_dir = base_dir / clip_name
    clip_dir.mkdir(parents=True, exist_ok=True)

    clip_segment_path = clip_dir / f"{clip_name}_segment.mp4"
    vertical_mp4_path = clip_dir / "pyavi" / "video_out_vertical.mp4"
    subtitle_output_path = clip_dir / "pyavi" / "video_with_subtitles.mp4"

    (clip_dir / "pywork").mkdir(exist_ok=True)
    pyframes_path = clip_dir / "pyframes"
    pyavi_path = clip_dir / "pyavi"
    audio_path = clip_dir / "pyavi" / "audio.wav"

    pyframes_path.mkdir(exist_ok=True)
    pyavi_path.mkdir(exist_ok=True)

    duration = end_time - start_time
    cut_command = (
        f"ffmpeg -i {original_video_path} -ss {start_time} -t {duration} "
        f"{clip_segment_path}"
    )
    subprocess.run(cut_command, shell=True, check=True, capture_output=True, text=True)

    extract_cmd = f"ffmpeg -i {clip_segment_path} -vn -acodec pcm_s16le -ar 16000 -ac 1 {audio_path}"
    subprocess.run(extract_cmd, shell=True, check=True, capture_output=True)

    shutil.copy(clip_segment_path, base_dir / f"{clip_name}.mp4")

    columbia_command = (
        f"python Columbia_test.py --videoName {clip_name} "
        f"--videoFolder {str(base_dir)} "
        f"--pretrainModel weight/finetuning_TalkSet.model"
    )

    columbia_start_time = time.time()
    # check=True: if speaker detection crashes, stop here with its real exit code
    # (its own error output is already printed to the logs above)
    subprocess.run(columbia_command, cwd="/asd", shell=True, check=True)
    columbia_end_time = time.time()
    print(
        f"Columbia script completed in {columbia_end_time - columbia_start_time:.2f} seconds"
    )

    tracks_path = clip_dir / "pywork" / "tracks.pckl"
    scores_path = clip_dir / "pywork" / "scores.pckl"
    if not tracks_path.exists() or not scores_path.exists():
        raise FileNotFoundError("Tracks or scores not found for clip")

    with open(tracks_path, "rb") as f:
        tracks = pickle.load(f)

    with open(scores_path, "rb") as f:
        scores = pickle.load(f)

    cvv_start_time = time.time()
    create_vertical_video(
        tracks, scores, pyframes_path, pyavi_path, audio_path, vertical_mp4_path
    )
    cvv_end_time = time.time()
    print(
        f"Clip {clip_index} vertical video creation time: {cvv_end_time - cvv_start_time:.2f} seconds"
    )

    create_subtitles_with_ffmpeg(
        transcript_segments,
        start_time,
        end_time,
        vertical_mp4_path,
        subtitle_output_path,
        max_words=5,
    )

    s3_client = boto3.client("s3")
    s3_client.upload_file(subtitle_output_path, bucket, output_s3_key)


@app.cls(
    gpu="L40S",
    timeout=900,
    retries=0,
    scaledown_window=20,
    secrets=[modal.Secret.from_name("ai-podcast-clipper-secret")],
    volumes={mount_path: volume},
)
class AiPodcastClipper:
    @modal.enter()
    def load_model(self):
        print("Loading models")

        self.whisperx_model = whisperx.load_model(
            "large-v2", device="cuda", compute_type="float16"
        )

        self.alignment_model, self.metadata = whisperx.load_align_model(
            language_code="en", device="cuda"
        )

        print("Transcription models loaded...")

        print("Creating gemini client...")
        self.gemini_client = genai.Client(api_key=os.environ["GEMINI_API_KEY"])

        print("Created gemini client...")

    def transcribe_video(self, base_dir: str, video_path: str) -> str:
        audio_path = base_dir / "audio.wav"
        extract_cmd = (
            f"ffmpeg -i {video_path} -vn -acodec pcm_s16le -ar 16000 -ac 1 {audio_path}"
        )
        subprocess.run(extract_cmd, shell=True, check=True, capture_output=True)

        print("Starting transcription with WhisperX...")
        start_time = time.time()

        audio = whisperx.load_audio(str(audio_path))
        result = self.whisperx_model.transcribe(audio, batch_size=16)

        result = whisperx.align(
            result["segments"],
            self.alignment_model,
            self.metadata,
            audio,
            device="cuda",
            return_char_alignments=False,
        )

        duration = time.time() - start_time
        print("Transcription and alignment took " + str(duration) + " seconds")

        segments = []

        if "word_segments" in result:
            for word_segment in result["word_segments"]:
                segments.append(
                    {
                        "start": word_segment["start"],
                        "end": word_segment["end"],
                        "word": word_segment["word"],
                    }
                )

        return json.dumps(segments)

    def _generate_with_retry(self, **kwargs):
        # Gemini sometimes returns 503 (overloaded) or 429 (rate limited) for a short time.
        # Retry a few times with growing waits instead of failing the whole job.
        from google.genai import errors as genai_errors

        waits = [5, 10, 20, 40]
        for attempt in range(len(waits) + 1):
            try:
                return self.gemini_client.models.generate_content(**kwargs)
            except (genai_errors.ServerError, genai_errors.ClientError) as e:
                code = getattr(e, "code", None)
                retryable = isinstance(e, genai_errors.ServerError) or code == 429
                if not retryable or attempt == len(waits):
                    raise
                print(f"Gemini error {code}, retrying in {waits[attempt]}s (attempt {attempt + 1}/{len(waits)})")
                time.sleep(waits[attempt])

    def identify_moments(self, transcript: dict):
        response = self._generate_with_retry(
            model="gemini-2.5-flash",
            contents="""
    This is a podcast video transcript consisting of word, along with each words's start and end time. I am looking to create clips between a minimum of 30 and maximum of 60 seconds long. The clip should never exceed 60 seconds.

    Your task is to find and extract stories, or question and their corresponding answers from the transcript.
    Each clip should begin with the question and conclude with the answer.
    It is acceptable for the clip to include a few additional sentences before a question if it aids in contextualizing the question.

    Please adhere to the following rules:
    - Ensure that clips do not overlap with one another.
    - Start and end timestamps of the clips should align perfectly with the sentence boundaries in the transcript.
    - Only use the start and end timestamps provided in the input. modifying timestamps is not allowed.
    - Format the output as a list of JSON objects, each representing a clip with 'start' and 'end' timestamps: [{"start": seconds, "end": seconds}, ...clip2, clip3]. The output should always be readable by the python json.loads function.
    - Aim to generate longer clips between 40-60 seconds, and ensure to include as much content from the context as viable.

    Avoid including:
    - Moments of greeting, thanking, or saying goodbye.
    - Non-question and answer interactions.

    If there are no valid clips to extract, the output should be an empty list [], in JSON format. Also readable by json.loads() in Python.

    The transcript is as follows:\n\n"""
            + str(transcript),
            # Ask for raw JSON so the reply can be parsed reliably
            config=genai_types.GenerateContentConfig(
                response_mime_type="application/json"
            ),
        )
        print(f"Identified moments response: {response.text}")
        return response.text or ""

    @modal.fastapi_endpoint(method="POST")
    def process_video(
        self,
        request: ProcessVideoRequest,
        token: HTTPAuthorizationCredentials = Depends(auth_scheme),
    ):
        if token.credentials != os.environ["AUTH_TOKEN"]:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Incorrect bearer token",
                headers={"WWW-Authenticate": "Bearer"},
            )

        bucket = (
            request.bucket or os.environ.get("S3_BUCKET_NAME") or DEFAULT_S3_BUCKET
        )

        if request.callback_url and request.uploaded_file_id:
            # Start the job in the background and reply right away.
            # The job calls callback_url (the website's /api/inngest-webhook) when it ends.
            AiPodcastClipper().run_pipeline_and_report.spawn(
                request.s3_key, bucket, request.uploaded_file_id, request.callback_url
            )
            return {"status": "started"}

        # No callback given (e.g. `modal run main.py`): run and wait, as before
        return self.run_pipeline(request.s3_key, bucket)

    @modal.method()
    def run_pipeline_and_report(
        self, s3_key: str, bucket: str, uploaded_file_id: str, callback_url: str
    ):
        try:
            result = self.run_pipeline(s3_key, bucket)
        except Exception as e:
            traceback.print_exc()
            result = {"status": "failed", "error": f"{type(e).__name__}: {e}"[:500]}

        payload = {"uploaded_file_id": uploaded_file_id, **result}
        send_callback(callback_url, payload)

    def run_pipeline(self, s3_key: str, bucket: str) -> dict:
        run_id = str(uuid.uuid4())
        base_dir = pathlib.Path("/tmp") / run_id
        base_dir.mkdir(parents=True, exist_ok=True)

        try:
            # Download video file
            video_path = base_dir / "input.mp4"
            s3_client = boto3.client("s3")
            s3_client.download_file(bucket, s3_key, str(video_path))

            # 1. Transcription
            transcript_segments_json = self.transcribe_video(base_dir, video_path)
            transcript_segments = json.loads(transcript_segments_json)

            # 2. Identify moments for clips
            print("Identifying clip moments")
            identified_moments_raw = self.identify_moments(transcript_segments)
            clip_moments = parse_clip_moments(identified_moments_raw)
            print(clip_moments)

            if not clip_moments:
                print("No clip-worthy moments found")
                return {"status": "no_clips", "clips_created": 0}

            # 3. Process clips
            # the number here is how many clips we generate from the podcast
            selected_moments = clip_moments[:1]
            for index, moment in enumerate(selected_moments):
                print(
                    f"Processing clip{index} from {moment['start']} to {moment['end']}"
                )
                process_clip(
                    base_dir,
                    video_path,
                    s3_key,
                    moment["start"],
                    moment["end"],
                    index,
                    transcript_segments,
                    bucket,
                )

            return {"status": "success", "clips_created": len(selected_moments)}
        finally:
            if base_dir.exists():
                print(f"Cleaning up temp dir {base_dir}")
                shutil.rmtree(base_dir, ignore_errors=True)


def send_callback(url: str, payload: dict):
    """Tell the website the job ended. Retries, because a lost callback leaves the upload waiting."""
    data = json.dumps(payload).encode()
    for attempt in range(3):
        try:
            req = urllib.request.Request(
                url,
                data=data,
                method="POST",
                headers={
                    "Content-Type": "application/json",
                    "Authorization": f"Bearer {os.environ['AUTH_TOKEN']}",
                },
            )
            with urllib.request.urlopen(req, timeout=30) as resp:
                print(f"Callback sent ({resp.status}): {payload}")
                return
        except Exception as e:
            print(f"Callback attempt {attempt + 1} failed: {e}")
            time.sleep(5 * (attempt + 1))
    print("Could not reach the callback URL; the website will time out and check S3 instead")


@app.local_entrypoint()
def main():
    import requests

    ai_podcast_clipper = AiPodcastClipper()

    url = ai_podcast_clipper.process_video.get_web_url()

    payload = {"s3_key": "test2/mi630min.mp4"}

    headers = {"Content-Type": "application/json", "Authorization": "Bearer 123321"}

    response = requests.post(url, json=payload, headers=headers)
    response.raise_for_status()
    result = response.json()
    print(result)
