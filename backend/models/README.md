# Models

`face_detection_yunet_2023mar.onnx`: YuNet face detector, from the OpenCV Model Zoo
(opencv/opencv_zoo, models/face_detection_yunet). MIT License, see `LICENSE-yunet.txt`.
sha256 8f2383e4dd3cfbb4553ea8718107fc0423210dc964f9f4280604804ed2552fa4.

Used only in memory by `backend/composition.py` to keep faces inside a photo slot when
a photo is cropped to the slot's shape. Nothing about the face is stored, logged or sent.
