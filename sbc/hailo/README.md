# Raspberry Pi 5 and Hailo-10H: train your own detector, run it on the Pi

Teach YOLOv8 to recognise particular people, toys or objects from your own labelled photos, compile it for the Hailo-10H on the [Raspberry Pi AI HAT+ 2](https://www.raspberrypi.com/products/ai-hat-plus-2/), and run it on the Pi with AWS IoT Greengrass. A web page on the Pi shows what the camera sees, with a box round everything found. It is an example for workshops and experiments, not a product.

```
your computer   hailo-upload DIR ──▶ S3: datasets/NAME/dataset.zip
                hailo-train NAME ──▶ Step Functions: SageMaker training job ──▶ SageMaker processing job
                                     (YOLOv8, GPU, ~5 min)                   (Hailo Dataflow Compiler, ~15 min)
                                                                              └─▶ S3: runs/RUN/output/model.zip
                hailo-deploy RUN THING ──▶ Greengrass: rpi-ex.HailoModel (the model) + rpi-ex.HailoDetect (the app)
the Pi          camera ──▶ two models on the Hailo-10H ──▶ http://<pi>:8080/ (the view, with boxes)
                                                      └──▶ MQTT: rpi/<thing>/detections (the count of each label)
```

The Pi runs **two models at once** on the Hailo-10H:

- the **general** model, `yolov8m_h10.hef` from Raspberry Pi OS's `hailo-models` package, which finds 80 everyday classes, `person` among them;
- **your fine-tuned** model, which knows only your classes: `alice`, `bob`, or six toys.

Where a box from your model overlaps a box from the general one (any class), your model's label takes its place, so each object gets one label, the more specific one: the general model's `teddy bear` becomes `Panda`, and a `person` becomes `alice`. Everything else the general model finds keeps its own label. On the page, your model's boxes are blue and the general model's grey.

**To recognise people.** Train one class per person; a `person` that your model does not relabel is someone it does not know. A detector trained on whole-person boxes learns what each person looked like in the photos: clothes, hair, build. On the day, in the same clothes, it names them well; on another day it may not. It is not identity and not face recognition, and it can name a stranger who looks like someone it knows. Photos of other people, left unlabelled, reduce that, and the score threshold trades missed names for wrong ones. Face recognition (face detection, then embeddings compared with enrolled faces) is the robust way to recognise people, and is a different pipeline with its own model licences. If you photograph people, ask them first, and delete the dataset when you are done.

You need:

- an AWS account and a computer as in the [Greengrass quick start](../greengrass/README.md), with `python3` and the AWS CLI;
- a **Raspberry Pi 5** with the **AI HAT+ 2** (Hailo-10H) and a camera, set up as a Greengrass core with the [Greengrass quick start](../greengrass/README.md), or from the `pi5-greengrass-classic-hailo` or `pi5-greengrass-lite-hailo` [image](../image/README.md);
- the **Hailo Dataflow Compiler**, which you download yourself (step 1);
- **labelled photos** in YOLO format ([The dataset](#the-dataset)).

## 1. Get the Hailo Dataflow Compiler

The compiler turns a trained model into a HEF, the file the Hailo-10H runs. It is Hailo's software, under Hailo's licence, so it is not in this repository: you download it, and it stays in your own AWS account.

1. Create an account on the [Hailo Developer Zone](https://hailo.ai/developer-zone/), and accept the licence for the software you download.
2. Under **Software Downloads**, choose the Hailo-10 products and download the **Dataflow Compiler** Python wheel for **Linux x86_64, Python 3.11**, at the version in this table:

   | Raspberry Pi OS package `h10-hailort` (on the Pi) | Dataflow Compiler | Hailo Model Zoo (cloned by the build) |
   |---|---|---|
   | 5.1.1 | 5.4.0 | v5.4.0 |

   On the Pi, `dpkg-query -W h10-hailort` shows its version. A newer HailoRT may need a newer compiler: check the table before you upgrade either. `sbc/hailo/install.sh` holds the Hailo packages so that `apt upgrade` does not change them.

The wheel goes to your bucket, and into a private image in your account's ECR, built there. Do not make that image public or share it: the compiler's licence is yours. Hailo's [Model Zoo](https://github.com/hailo-ai/hailo_model_zoo) is open source (MIT); the image build clones it at the tag that matches the compiler.

## 2. Set up the cloud side (on your computer)

```sh
rpi-aws-examples/tools/hailo-setup --dfc ~/Downloads/hailo_dataflow_compiler-5.4.0-py3-none-linux_x86_64.whl
```

This deploys the CloudFormation stack [`rpi-ex-hailo`](cloud/rpi-ex-hailo.yaml) (a bucket, two private image repositories, a CodeBuild project, a state machine and their roles), uploads the wheel to the bucket, and builds the training and compiling images in CodeBuild. The first run takes about 15 minutes, most of it the builds; later runs rebuild an image only when its files have changed.

**SageMaker quotas.** New accounts may have a quota of 0 for SageMaker instances. `hailo-setup` warns if training on `ml.g4dn.xlarge` is 0. In the console, **Service Quotas** → **Amazon SageMaker**, ask for 1 of each:

- `ml.g4dn.xlarge for training job usage`;
- `ml.c5.4xlarge for processing job usage`.

Or train on a CPU: `hailo-train NAME --instance-type ml.c5.4xlarge`, which also needs `ml.c5.4xlarge for training job usage`.

## 3. Upload your photos (on your computer)

```sh
rpi-aws-examples/tools/hailo-upload my-dataset --name toys
```

`hailo-upload` checks the folder against [the rules](#the-dataset) and lists every problem at once; nothing is uploaded until there are none. Then it zips the class names, images and labels (nothing else) and uploads them as `datasets/toys/dataset.zip`, replacing any earlier dataset called `toys`. It also prints how many boxes each class has, and warns where there are too few.

## 4. Train and compile (on your computer)

```sh
rpi-aws-examples/tools/hailo-train toys --wait
```

This starts a run, named `toys-<date and time>`, of the state machine `rpi-ex-hailo-train`:

1. A **SageMaker training job** fine-tunes YOLOv8n (`--size s` for YOLOv8s: slower, often more accurate) for 50 epochs (`--epochs`), on a GPU, and exports it to ONNX. With 160 photos, training takes about 3 minutes, and the job 5 to 6 with start-up; on-demand GPUs are sometimes short, and the job then waits for one.
2. A **SageMaker processing job** compiles it with the Dataflow Compiler for the Hailo-10H, about 15 minutes on a CPU. It checks the compiled model before packing it: the output layers are the ones expected, and the compiler's emulator gives one class per label.

`--wait` prints progress each minute and, at the end, the scores on the validation photos (`mAP50` near 1 is good; with few validation photos, treat it as a rough guide). Without `--wait`, follow a run later with `hailo-train --follow RUN`, or in the Step Functions console (the link is printed).

The run's results are in `runs/RUN/output/` in the bucket: `model.zip` (`model.hef`, `labels.json`, `manifest.json`), `metrics.json` and the compiler's log, `compile.log`.

With fewer than 1,024 photos, the compiler calibrates on what there is, at a lower optimisation level. That is fine for this example: it scored well on 160 photos of toys.

## 5. Prepare the Pi (on the Pi)

Skip this with the `pi5-greengrass-*-hailo` images, which have it all.

On a Pi 5 set up with the [Greengrass quick start](../greengrass/README.md), with the AI HAT+ 2 and a camera fitted:

```sh
sudo apt update && sudo apt full-upgrade -y && sudo reboot      # the driver builds for the running kernel
sudo rpi-aws-examples/sbc/hailo/install.sh
sudo reboot                                                     # if it says so, to load the driver
hailortcli fw-control identify                                  # the Hailo-10H answers
```

[`install.sh`](install.sh) installs, from Raspberry Pi OS: HailoRT for the Hailo-10H and its driver (built with DKMS), `hailo-models`, picamera2 and OpenCV. It makes the Python environment the app runs with, `/opt/rpi-aws-examples/hailo/venv`, and adds the Greengrass components' user to the `video` group, for the camera. It refuses to run beside the Hailo-8 packages (`hailo-all`), which cannot be installed together with these.

## 6. Deploy (on your computer)

```sh
rpi-aws-examples/tools/hailo-deploy toys-<date and time> rpi-ex-<id>
```

`hailo-deploy`:

- lets the core's token-exchange role, `rpi-ex-gg-tes`, read the models and components in the bucket;
- publishes the run's model as a new version of `rpi-ex.HailoModel`, and the app, `rpi-ex.HailoDetect`;
- adds the core to the thing group `rpi-ex-hailo` and deploys both to it. The group is the Hailo example's own, so the hello deployment stays.

The first deployment takes a few minutes. Each later `hailo-deploy` of a new run replaces the model; deploying an earlier version of `rpi-ex.HailoModel` from the Greengrass console puts the earlier model back.

## 7. See it

- **The page:** `http://<the Pi's host name>.local:8080/`, from a computer on the same network. It shows the live view with the boxes, and lists what each model found, with the best score for each label. It has **no password**: anyone on the network can watch. Keep it on a network you trust, or set `bind` to `127.0.0.1` (below) and use an SSH tunnel: `ssh -L 8080:localhost:8080 pi@<pi>.local`, then `http://localhost:8080/`.
- **MQTT:** in the console, **AWS IoT** → **Test** → **MQTT test client**, subscribe to `rpi/#`. Every 10 seconds, `rpi/rpi-ex-<id>/detections` gets the count of each label in view, after your model's labels have replaced the general model's: `{"counts": {"Panda": 1, "person": 1}, "fps": 18.8}`. No image leaves the Pi. To act on it, an [AWS IoT rule](https://docs.aws.amazon.com/iot/latest/developerguide/iot-rules.html) can select on the counts: for example `SELECT * FROM 'rpi/+/detections' WHERE counts.person > 0` for someone your model does not know.
- **The component's log**, on the Pi: `sudo tail -f /greengrass/v2/logs/rpi-ex.HailoDetect.log` (Classic) or `journalctl -fu ggl.rpi-ex.HailoDetect` (Lite).

Each model gets about half the frame rate it would have alone, as they take turns on the chip.

## The dataset

```
my-dataset/
├── data.yaml                    names: [alice, bob]       (or classes.txt, one name per line)
├── images/
│   ├── train/*.jpg|*.jpeg|*.png
│   └── val/…                    optional: without it, 10% of train is held back for validation
└── labels/
    ├── train/*.txt              one per image, same name; empty or missing: nothing in that image
    └── val/…
```

- One line per object: `class cx cy w h`. `class` counts from 0 in the order of the names; the box's centre, width and height are fractions (0 to 1) of the image's width and height.
- The YOLO exports of Label Studio and CVAT (`images/`, `labels/`, `classes.txt`) work as they are, with or without `train/` and `val/` folders; so does a folder with one top-level folder inside it.
- Names: letters, digits, space, `_` and `-`, at most 64 characters.
- Any image size: training resizes to 640 × 640.
- Aim for at least 100 photos and 50 boxes for each class, in varied light, distance, pose and background. `hailo-upload` warns below that, but carries on.

**To recognise people:** one class per person (`alice`, `bob`), with a box round the whole person. **Leave other people unlabelled**, and include photos of them: they teach the model whom it does not know. Do not add a `person` class; the general model provides that, and `hailo-upload` warns if a class is called `person`.

## Settings

The component's configuration, set with a configuration update in the deployment (in the Greengrass console, **Deployments** → `rpi-ex-hailo` → **Revise**, or the `--components` of `aws greengrassv2 create-deployment`):

| Setting | Default | Does |
|---|---|---|
| `port` | `8080` | The page's port |
| `bind` | `0.0.0.0` | The address the page listens on: `127.0.0.1` for this Pi only (use an SSH tunnel) |
| `scoreThreshold` | `0.35` | The general model's boxes below this score are dropped |
| `tunedScoreThreshold` | `0.25` | Your model's boxes below this score are dropped. Higher: fewer wrong labels, more missed. Lower than the general model's, because a model trained on a few hundred photos is less sure of itself |
| `matchIou` | `0.5` | How much your model's box must overlap a general one (intersection over union) to take its place |
| `publishIntervalSeconds` | `10` | How often the counts go to `rpi/<thing>/detections`; `0` sends none |

## What gets created, and what it costs

`hailo-setup` creates the stack `rpi-ex-hailo`, in your Region:

- the bucket `rpi-ex-hailo-<account>-<Region>` (encrypted, private, TLS only): `datasets/`, `runs/`, `toolchain/` (the compiler's wheel), `components/` and `build/` (the image builds' sources, deleted after 7 days);
- the private ECR repositories `rpi-ex-hailo-train` and `rpi-ex-hailo-compile`, keeping the last 3 images of each;
- the CodeBuild project `rpi-ex-hailo-images` and its log group;
- the state machine `rpi-ex-hailo-train`;
- the roles `rpi-ex-hailo-codebuild`, `rpi-ex-hailo-sagemaker` and `rpi-ex-hailo-states`.

`hailo-deploy` adds the components `rpi-ex.HailoModel` and `rpi-ex.HailoDetect`, the thing group `rpi-ex-hailo`, and an inline policy on the role `rpi-ex-gg-tes`.

What costs money:

- **each training run:** a few minutes of `ml.g4dn.xlarge` and about 15 minutes of `ml.c5.4xlarge`, so well under a dollar a run;
- **each image build:** a few minutes of CodeBuild's `BUILD_GENERAL1_LARGE`, the first time and when an image's files change;
- **storage, while it is there:** about 2 GB in ECR and S3 (the images, the 0.5 GB wheel, the photos and models), a few cents a month.

See [SageMaker](https://aws.amazon.com/sagemaker/pricing/), [CodeBuild](https://aws.amazon.com/codebuild/pricing/), [ECR](https://aws.amazon.com/ecr/pricing/) and [S3](https://aws.amazon.com/s3/pricing/) pricing. Nothing runs between training runs.

### Permissions

Your identity needs, in addition to the [Greengrass quick start's](../greengrass/README.md#permissions):

- **CloudFormation** to deploy and delete the stack, with **IAM** role creation (`CAPABILITY_NAMED_IAM`) for its three roles, and `iam:PutRolePolicy` and `DeleteRolePolicy` on `rpi-ex-gg-tes`;
- **S3**, **ECR**, **CodeBuild** (`StartBuild`, `BatchGetBuilds`), **Step Functions** (`StartExecution`, `DescribeExecution`, `ListExecutions`, `StopExecution`), **SageMaker** (`DescribeTrainingJob`, `DescribeProcessingJob`), **Service Quotas** (`GetServiceQuota`) and **CloudWatch Logs**, on the stack's resources.

`AdministratorAccess` in a sandbox account is simplest for a workshop.

## Where things are

| Path | What |
|---|---|
| [`cloud/rpi-ex-hailo.yaml`](cloud/rpi-ex-hailo.yaml) | The CloudFormation stack |
| [`cloud/train/`](cloud/train/) | The training image: [`dataset.py`](cloud/train/dataset.py) (the dataset's rules, also run by `hailo-upload`) and [`train.py`](cloud/train/train.py) |
| [`cloud/compile/`](cloud/compile/) | The compiling image: [`compile.py`](cloud/compile/compile.py) runs the Model Zoo's `hailomz compile` and checks its output |
| [`greengrass/detect/`](greengrass/detect/) | `rpi-ex.HailoDetect`: [`detect.py`](greengrass/detect/detect.py), its page and its recipe |
| [`greengrass/model/`](greengrass/model/) | `rpi-ex.HailoModel`'s recipe |
| [`install.sh`](install.sh) | Prepares a Pi; the image layer [`rpi-aws-examples-hailo`](../image/layer/rpi-aws-examples-hailo.yaml) runs it too |
| `/opt/rpi-aws-examples/hailo/venv` | On the Pi: the app's Python, with HailoRT, picamera2 and OpenCV from Raspberry Pi OS |
| `/usr/share/hailo-models/yolov8m_h10.hef` | On the Pi: the general model |

## When it does not work

- **`hailo-train` waits at "training: InProgress Pending":** SageMaker is waiting for a GPU. It usually gets one within minutes. If not, stop the run in the Step Functions console and train on a CPU (`--instance-type ml.c5.4xlarge`).
- **A run fails with `ResourceLimitExceeded`:** the instance quota is 0: see [step 2](#2-set-up-the-cloud-side-on-your-computer).
- **A run fails in training:** `hailo-train` prints the reason; a broken dataset lists its problems. The full log is in CloudWatch, **Log groups** → `/aws/sagemaker/TrainingJobs`.
- **A run fails in compiling:** the end of `compile.log` in `runs/RUN/output/` (or `/aws/sagemaker/ProcessingJobs`) says why. A different compiler version from the table may name the model's layers differently.
- **The component is BROKEN, "no /opt/rpi-aws-examples/hailo/venv/bin/python3":** run `sbc/hailo/install.sh` on the Pi (step 5).
- **"cannot open" the camera, or no frames:** another program has it (libcamera allows one user at a time), or the components' user is not in the `video` group: `id ggc_user` (Classic) or `id gg_component` (Lite). `install.sh` adds it; restart the nucleus after.
- **HailoRT cannot find the device:** `ls /dev/hailo0` and `hailortcli fw-control identify`. After a kernel update, DKMS rebuilds the driver at the next boot: `dkms status` shows it.
- **"its NMS has N classes, but there are M labels":** `model.hef` and `labels.json` come from different runs. Deploy the run again.
- **The page is slow:** each model gets half the chip.
- **Your model finds an object only some of the time, and the general model's label (`teddy bear`) shows instead:** your model is not sure enough. More photos of each class help most, in the light, distances and angles the camera will see; then a larger model (`hailo-train NAME --size s`) or more epochs. Lowering `tunedScoreThreshold` finds more, with more wrong labels.

## Licences

This repository's code is BSD-3-Clause. What it uses is not all so:

- **Ultralytics** (training, installed from PyPI in your own image) is **AGPL-3.0**, and in Ultralytics' reading so are the YOLOv8 weights and models trained from them, the stock `yolov8m_h10.hef` among them. For an open example that is met; to build a product on it, see [Ultralytics' licensing](https://www.ultralytics.com/license), or train a permissively licensed model instead.
- **The Hailo Dataflow Compiler** is under Hailo's licence, which you accept when you download it. It is never in this repository, and stays private in your account.
- **HailoRT and its driver** (`h10-hailort`, `h10-hailort-pcie-driver`) are proprietary, from Raspberry Pi's archive. An image built with the `rpi-aws-examples-hailo` layer contains them: fine for cards you hand out at a workshop, but ask Hailo before publishing a built image.
- **HailoRT's Python API**, **the Model Zoo** and **`hailo-models`** are MIT; picamera2 is BSD-2-Clause; OpenCV and the AWS IoT Device SDK are Apache-2.0.

## Remove everything

```sh
# on your computer: deployments, components, thing group, then the stack (bucket and images emptied first)
rpi-aws-examples/tools/hailo-teardown
# the core itself, when you are done with it: see the Greengrass quick start
```

Removing the core from the group removes the two components from the Pi. The packages `install.sh` installed stay; remove them with `sudo apt-mark unhold h10-hailort python3-h10-hailort h10-hailort-pcie-driver && sudo apt purge h10-hailort python3-h10-hailort h10-hailort-pcie-driver hailo-models`, and the app's Python with `sudo rm -rf /opt/rpi-aws-examples/hailo`.
